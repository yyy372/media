#!/usr/bin/env python
# -*- coding: UTF-8 -*-

'''
@Project: NarratoAI
@File   : 短剧解说脚本生成
@Author : 小林同学
@Date   : 2025/5/10 下午10:26 
'''
import os
import json
import time
import traceback
import html
import hashlib
import streamlit as st
from loguru import logger

from app.config import config
from app.utils import utils
from app.services.SDE.short_drama_explanation import (
    analyze_subtitle,
    generate_narration_copy as generate_narration_copy_legacy,
    match_narration_copy_to_script as match_narration_copy_to_script_legacy,
)
from app.services.subtitle_text import read_subtitle_text
from app.services.short_drama_narration_validation import (
    normalize_script_video_sources,
)
from app.services.script_order import normalize_script_item_order
from app.services.tavily_search import TavilySearchError, format_search_context, search_story_context
# 导入新的LLM服务模块 - 确保提供商被注册
import app.services.llm  # 这会触发提供商注册
from app.services.llm.migration_adapter import SubtitleAnalyzerAdapter
import re


PUBLIC_SCRIPT_FIELDS = ["_id", "video_id", "video_name", "timestamp", "picture", "narration", "OST", "role"]
SHORT_DRAMA_PROMPT_CATEGORY = "short_drama_narration"
FILM_TV_PROMPT_CATEGORY = "film_tv_narration"
SHORT_DRAMA_SEARCH_KEYWORDS = "短剧 剧情 介绍 人物 结局"
FILM_TV_SEARCH_KEYWORDS = "影视 剧情 介绍 人物 结局 电影 电视剧"


def _normalize_paths(paths):
    if isinstance(paths, str):
        paths = [paths]
    if not paths:
        return []

    normalized_paths = []
    seen = set()
    for path in paths:
        if not isinstance(path, str):
            continue
        path = path.strip()
        if not path or path in seen:
            continue
        normalized_paths.append(path)
        seen.add(path)
    return normalized_paths


def _build_combined_subtitle_content(subtitle_paths, video_paths=None):
    sections = []
    video_paths = _normalize_paths(video_paths)
    for index, subtitle_path in enumerate(_normalize_paths(subtitle_paths), start=1):
        if not os.path.exists(subtitle_path):
            continue

        video_path = video_paths[index - 1] if index <= len(video_paths) else ""
        if video_path:
            header = (
                f"# 视频 {index}: {os.path.basename(video_path)}\n"
                f"字幕文件: {os.path.basename(subtitle_path)}"
            )
        else:
            header = f"# 视频 {index}\n字幕文件: {os.path.basename(subtitle_path)}"
        sections.append(f"{header}\n{read_subtitle_text(subtitle_path).text}".strip())

    return "\n\n".join(sections)


def _normalize_narration_items_video_sources(items, video_paths):
    return normalize_script_video_sources(items, _normalize_paths(video_paths))


def _prepare_subtitle_with_exclusions(subtitle_content, video_paths, analyzer=None):
    """检测片头曲/片尾曲/歌词/广告区间，并从送给 LLM 的字幕中剔除这些区间。

    返回 (带排除说明的字幕文本, 剔除后的纯字幕文本, 区间列表)。
    """
    from app.services import op_detector

    video_paths = _normalize_paths(video_paths)
    video_path = video_paths[0] if video_paths else None
    llm_fn = getattr(analyzer, "detect_non_story_ranges", None) if analyzer else None
    try:
        ranges = op_detector.detect_non_story_ranges(
            subtitle_content,
            video_path=video_path,
            llm_json_fn=llm_fn,
        )
    except Exception as exc:
        logger.warning(f"片头曲/非剧情区间检测失败（忽略）: {exc}")
        ranges = []
    cleaned = op_detector.strip_subtitle_ranges(subtitle_content, ranges)
    note = op_detector.format_ranges_note(ranges)
    final = f"{note}\n\n{cleaned}" if note else cleaned
    try:
        st.session_state["op_exclude_ranges"] = ranges
    except Exception:
        pass
    if ranges:
        logger.info(
            "已识别并排除非剧情区间: "
            + ", ".join(
                f"{op_detector.fmt_clock(r['start'])}-{op_detector.fmt_clock(r['end'])} {r.get('type')}"
                for r in ranges
            )
        )
    return final, cleaned, ranges, note


def _strip_planner_only_fields(items):
    return [
        {field: item[field] for field in PUBLIC_SCRIPT_FIELDS if field in item}
        for item in items
        if isinstance(item, dict)
    ]


def _format_progress_status(progress, message: str = "", tr=lambda key: key):
    message = str(message or "").strip()
    if message:
        return message
    return f"{tr('Progress')}: {progress}%"


def parse_and_fix_json(json_string):
    """
    解析并修复JSON字符串

    Args:
        json_string: 待解析的JSON字符串

    Returns:
        dict: 解析后的字典，如果解析失败返回None
    """
    if not json_string or not json_string.strip():
        logger.error("JSON字符串为空")
        return None

    # 清理字符串
    json_string = json_string.strip()

    # 尝试直接解析
    try:
        return json.loads(json_string)
    except json.JSONDecodeError as e:
        logger.warning(f"直接JSON解析失败: {e}")

    # 尝试修复双大括号问题（LLM生成的常见问题）
    try:
        # 将双大括号替换为单大括号
        fixed_braces = json_string.replace('{{', '{').replace('}}', '}')
        logger.info("修复双大括号格式")
        return json.loads(fixed_braces)
    except json.JSONDecodeError:
        pass

    # 尝试提取JSON部分
    try:
        # 查找JSON代码块
        json_match = re.search(r'```json\s*(.*?)\s*```', json_string, re.DOTALL)
        if json_match:
            json_content = json_match.group(1).strip()
            logger.info("从代码块中提取JSON内容")
            return json.loads(json_content)
    except json.JSONDecodeError:
        pass

    # 尝试查找大括号包围的内容
    try:
        # 查找第一个 { 到最后一个 } 的内容
        start_idx = json_string.find('{')
        end_idx = json_string.rfind('}')
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            json_content = json_string[start_idx:end_idx+1]
            logger.info("提取大括号包围的JSON内容")
            return json.loads(json_content)
    except json.JSONDecodeError:
        pass

    # 尝试综合修复JSON格式问题
    try:
        fixed_json = json_string

        # 1. 修复双大括号问题
        fixed_json = fixed_json.replace('{{', '{').replace('}}', '}')

        # 2. 提取JSON内容（如果有其他文本包围）
        start_idx = fixed_json.find('{')
        end_idx = fixed_json.rfind('}')
        if start_idx != -1 and end_idx != -1 and end_idx > start_idx:
            fixed_json = fixed_json[start_idx:end_idx+1]

        # 3. 移除注释
        fixed_json = re.sub(r'#.*', '', fixed_json)
        fixed_json = re.sub(r'//.*', '', fixed_json)

        # 4. 移除多余的逗号
        fixed_json = re.sub(r',\s*}', '}', fixed_json)
        fixed_json = re.sub(r',\s*]', ']', fixed_json)

        # 5. 修复单引号
        fixed_json = re.sub(r"'([^']*)':", r'"\1":', fixed_json)

        # 6. 修复没有引号的属性名，仅匹配对象边界后的 key，避免误伤时间戳等字符串值
        fixed_json = re.sub(r'([{\[,]\s*)([A-Za-z_][A-Za-z0-9_]*)(\s*:)', r'\1"\2"\3', fixed_json)

        # 7. 修复重复的引号
        fixed_json = re.sub(r'""([^"]*?)""', r'"\1"', fixed_json)

        logger.info("尝试综合修复JSON格式问题后解析")
        return json.loads(fixed_json)
    except json.JSONDecodeError as e:
        logger.debug(f"综合修复失败: {e}")
        pass

    # 如果所有方法都失败，直接返回 None，避免生成不可剪辑的默认假脚本
    logger.error(f"所有JSON解析方法都失败，原始内容: {json_string[:200]}...")
    return None


def _get_tavily_api_key() -> str:
    return (
        st.session_state.get("tavily_api_key")
        or config.app.get("tavily_api_key")
        or ""
    ).strip()


def _build_tavily_context(
    title: str,
    tr=lambda key: key,
    search_keywords: str = SHORT_DRAMA_SEARCH_KEYWORDS,
    empty_title_message_key: str = "Please enter short drama name before web search",
) -> str | None:
    title = str(title or "").strip()
    if not title:
        st.error(tr(empty_title_message_key))
        return None

    api_key = _get_tavily_api_key()
    if not api_key:
        st.error(tr("Please configure Tavily API Key in Basic Settings"))
        return None

    try:
        search_data = search_story_context(
            title,
            api_key,
            search_keywords=search_keywords,
            empty_name_message=tr(empty_title_message_key),
            search_depth=config.app.get("tavily_search_depth", "basic"),
            max_results=config.app.get("tavily_max_results", 5),
        )
        return format_search_context(search_data)
    except TavilySearchError as e:
        logger.error(f"Tavily 短剧检索失败: {str(e)}")
        st.error(f"{tr('Tavily search failed')}: {str(e)}")
        return None
    except Exception as e:
        logger.error(f"Tavily 短剧检索异常: {traceback.format_exc()}")
        st.error(f"{tr('Tavily search failed')}: {str(e)}")
        return None


def _build_plot_analysis_input(
    subtitle_content: str,
    short_name: str = "",
    enable_web_search: bool = False,
    tr=lambda key: key,
    search_keywords: str = SHORT_DRAMA_SEARCH_KEYWORDS,
    empty_title_message_key: str = "Please enter short drama name before web search",
    web_search_context_description: str = "短剧名称、人物关系、剧情背景和公开剧情梗概",
) -> str | None:
    subtitle_content = str(subtitle_content or "").strip()
    if not enable_web_search:
        return subtitle_content

    tavily_context = _build_tavily_context(
        short_name,
        tr,
        search_keywords=search_keywords,
        empty_title_message_key=empty_title_message_key,
    )
    if tavily_context is None:
        return None

    return f"""# 分析补充说明
请先参考 Tavily 联网检索结果理解{web_search_context_description}，再结合原始字幕完成剧情理解。
如果联网检索结果与字幕内容冲突，请以字幕内容为准；时间戳必须只从字幕内容中提取。

{tavily_context}

# 原始字幕
{subtitle_content}"""


def analyze_short_drama_plot(
    subtitle_path,
    temperature,
    tr=lambda key: key,
    subtitle_content=None,
    short_name: str = "",
    enable_web_search: bool = False,
    video_paths=None,
    prompt_category: str = SHORT_DRAMA_PROMPT_CATEGORY,
    search_keywords: str = SHORT_DRAMA_SEARCH_KEYWORDS,
    empty_title_message_key: str = "Please enter short drama name before web search",
    web_search_context_description: str = "短剧名称、人物关系、剧情背景和公开剧情梗概",
):
    """仅执行短剧字幕剧情理解，返回可编辑的剧情分析文本。"""
    subtitle_paths = _normalize_paths(subtitle_path)
    if not subtitle_paths:
        st.error(tr("Please generate or upload subtitles first"))
        return None
    missing_subtitle_paths = [path for path in subtitle_paths if not os.path.exists(path)]
    if missing_subtitle_paths:
        st.error(tr("Subtitle file does not exist"))
        return None

    text_provider = config.app.get('text_llm_provider', 'gemini').lower()
    text_api_key = config.app.get(f'text_{text_provider}_api_key')
    text_model = config.app.get(f'text_{text_provider}_model_name')
    text_base_url = config.app.get(f'text_{text_provider}_base_url')

    subtitle_content = str(subtitle_content or "").strip() or _build_combined_subtitle_content(
        subtitle_paths,
        video_paths,
    )
    if not subtitle_content:
        st.error(tr("Subtitle file is empty or unreadable"))
        return None

    plot_analysis_input = _build_plot_analysis_input(
        subtitle_content,
        short_name=short_name,
        enable_web_search=enable_web_search,
        tr=tr,
        search_keywords=search_keywords,
        empty_title_message_key=empty_title_message_key,
        web_search_context_description=web_search_context_description,
    )
    if plot_analysis_input is None:
        return None

    try:
        logger.info("使用新的LLM服务架构进行字幕分析")
        analyzer = SubtitleAnalyzerAdapter(
            text_api_key,
            text_model,
            text_base_url,
            text_provider,
            prompt_category=prompt_category,
        )
        analysis_result = analyzer.analyze_subtitle(plot_analysis_input)
    except Exception as e:
        logger.warning(f"使用新LLM服务失败，回退到旧实现: {str(e)}")
        analysis_result = analyze_subtitle(
            subtitle_content=plot_analysis_input,
            api_key=text_api_key,
            model=text_model,
            base_url=text_base_url,
            save_result=True,
            temperature=temperature,
            provider=text_provider,
            prompt_category=prompt_category,
        )

    if analysis_result["status"] != "success":
        logger.error(f"分析失败: {analysis_result['message']}")
        st.error(tr("Script generation failed check logs"))
        return None

    return analysis_result["analysis"]


def _split_subtitle_chunks(content: str, max_chars: int = 12000):
    blocks = re.split(r"\n\s*\n", str(content or ""))
    chunks, cur = [], []
    cur_len = 0
    for block in blocks:
        if not block.strip():
            continue
        if cur and cur_len + len(block) + 2 > max_chars:
            chunks.append("\n\n".join(cur))
            cur, cur_len = [], 0
        cur.append(block)
        cur_len += len(block) + 2
    if cur:
        chunks.append("\n\n".join(cur))
    return chunks or ([content] if content else [])


def _get_text_analyzer(prompt_category: str):
    text_provider = config.app.get("text_llm_provider", "gemini").lower()
    return SubtitleAnalyzerAdapter(
        config.app.get(f"text_{text_provider}_api_key"),
        config.app.get(f"text_{text_provider}_model_name"),
        config.app.get(f"text_{text_provider}_base_url"),
        text_provider,
        prompt_category=prompt_category,
    )


def _condense_subtitle_content(subtitle_content: str, prompt_category: str, temperature: float = 0.3) -> str:
    """分层管线第一层：长字幕按块做剧情摘要，再交给后续步骤，避免整集字幕一次塞爆上下文。"""
    if not config.app.get("llm_chunked_enabled", True):
        return subtitle_content
    max_chars = int(config.app.get("llm_chunk_max_chars", 12000) or 12000)
    if len(subtitle_content) <= max_chars:
        return subtitle_content
    chunks = _split_subtitle_chunks(subtitle_content, max_chars=max_chars)
    if len(chunks) <= 1:
        return subtitle_content
    try:
        from concurrent.futures import ThreadPoolExecutor

        workers = max(1, min(4, int(config.app.get("llm_chunk_workers", 3) or 3)))

        def summarize_chunk(idx_chunk):
            idx, chunk = idx_chunk
            analyzer = _get_text_analyzer(prompt_category)
            prompt = (
                f"以下是第 {idx}/{len(chunks)} 段视频字幕（含时间戳）。请用 120~200 字概括本段关键剧情、"
                "人物动作、情绪转折和关键时间戳，不要展开分析、不要评论，只输出摘要正文。\n\n" + chunk
            )
            summary = analyzer._generate_plain_text(prompt, "你是影视剧情分析师，只输出精炼时间线摘要。", min(float(temperature), 0.3))
            return f"【第 {idx} 段字幕摘要】\n{summary}"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            summaries = list(pool.map(summarize_chunk, list(enumerate(chunks, start=1))))
        condensed = "\n\n".join(summaries)
        logger.info(f"长字幕分层摘要完成: {len(subtitle_content)} 字 -> {len(condensed)} 字（{len(chunks)} 块，{workers} 并发）")
        return condensed
    except Exception as exc:
        logger.warning(f"长字幕分层摘要失败，回退使用原字幕: {exc}")
        return subtitle_content


def _match_script_chunked(analyzer, subtitle_content: str, narration_copy: str, scene_suffix: str,
                          max_chars: int, **kwargs) -> dict:
    """分层管线第二层：字幕按块分别匹配解说句，再合并去重，降低单次长上下文失真。"""
    chunks = _split_subtitle_chunks(subtitle_content, max_chars=max_chars)
    if len(chunks) <= 1:
        return None
    from concurrent.futures import ThreadPoolExecutor

    workers = max(1, min(4, int(config.app.get("llm_chunk_workers", 3) or 3)))

    def match_chunk(idx_chunk):
        idx, chunk = idx_chunk
        chunk_input = (
            chunk + (scene_suffix or "") +
            f"\n\n【注意】本次只匹配以上第 {idx}/{len(chunks)} 段字幕；"
            "只输出能在本段字幕中找到对应画面的解说句，时间戳必须取自本段字幕；找不到对应画面的句子不要输出。"
        )
        local_analyzer = SubtitleAnalyzerAdapter(
            analyzer.api_key, analyzer.model, analyzer.base_url, analyzer.provider,
            prompt_category=analyzer.prompt_category,
        )
        try:
            res = local_analyzer.match_narration_copy_to_script(
                subtitle_content=chunk_input,
                narration_copy=narration_copy,
                **kwargs,
            )
            if res.get("status") != "success":
                return []
            data = parse_and_fix_json(res.get("narration_script") or "")
            items = data.get("items") if isinstance(data, dict) else None
            return items if isinstance(items, list) else []
        except Exception as exc:
            logger.warning(f"第 {idx} 段字幕匹配失败: {exc}")
            return []

    with ThreadPoolExecutor(max_workers=workers) as pool:
        chunk_results = list(pool.map(match_chunk, list(enumerate(chunks, start=1))))
    all_items = []
    for items in chunk_results:
        all_items.extend(items or [])
    if not all_items:
        return None
    # 按解说句去重（保留首次出现），保持原顺序，后续由 normalize_script_item_order 处理
    seen = set()
    merged = []
    for item in all_items:
        if not isinstance(item, dict):
            continue
        key = re.sub(r"\s+", "", str(item.get("narration") or ""))
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        merged.append(item)
    logger.info(f"分段匹配完成: {len(chunks)} 块 -> {len(merged)} 段脚本")
    return {"status": "success", "narration_script": json.dumps({"items": merged}, ensure_ascii=False)}


def generate_short_drama_narration_copy(
    subtitle_path,
    video_theme,
    temperature,
    tr=lambda key: key,
    plot_analysis=None,
    subtitle_content=None,
    enable_web_search: bool = False,
    video_paths=None,
    narration_language: str = "简体中文（中国）",
    drama_genre: str = "逆袭/复仇",
    prompt_category: str = SHORT_DRAMA_PROMPT_CATEGORY,
    search_keywords: str = SHORT_DRAMA_SEARCH_KEYWORDS,
    empty_title_message_key: str = "Please enter short drama name before web search",
    web_search_context_description: str = "短剧名称、人物关系、剧情背景和公开剧情梗概",
    narration_word_count: int = 500,
):
    """生成可由用户审核修改的短剧解说正文，不绑定时间戳。"""
    subtitle_paths = _normalize_paths(subtitle_path)
    if not subtitle_paths:
        st.error(tr("Please generate or upload subtitles first"))
        return None
    missing_subtitle_paths = [path for path in subtitle_paths if not os.path.exists(path)]
    if missing_subtitle_paths:
        st.error(tr("Subtitle file does not exist"))
        return None

    selected_video_paths = _normalize_paths(video_paths)
    subtitle_content = str(subtitle_content or "").strip() or _build_combined_subtitle_content(
        subtitle_paths,
        selected_video_paths,
    )
    if not subtitle_content:
        st.error(tr("Subtitle file is empty or unreadable"))
        return None

    text_provider = config.app.get('text_llm_provider', 'gemini').lower()
    text_api_key = config.app.get(f'text_{text_provider}_api_key')
    text_model = config.app.get(f'text_{text_provider}_model_name')
    text_base_url = config.app.get(f'text_{text_provider}_base_url')

    try:
        analyzer = SubtitleAnalyzerAdapter(
            text_api_key,
            text_model,
            text_base_url,
            text_provider,
            prompt_category=prompt_category,
        )
    except Exception as exc:
        logger.warning(f"初始化 LLM 适配器失败: {exc}")
        analyzer = None

    subtitle_for_llm, _cleaned_subtitle, _exclude_ranges, _exclude_note = _prepare_subtitle_with_exclusions(
        subtitle_content, selected_video_paths, analyzer
    )

    analysis_text = str(plot_analysis or "").strip()
    if not analysis_text:
        analysis_text = analyze_short_drama_plot(
            subtitle_paths,
            temperature,
            tr,
            subtitle_content=subtitle_for_llm,
            short_name=video_theme,
            enable_web_search=enable_web_search,
            video_paths=selected_video_paths,
            prompt_category=prompt_category,
            search_keywords=search_keywords,
            empty_title_message_key=empty_title_message_key,
            web_search_context_description=web_search_context_description,
        )
        if not analysis_text:
            return None

    try:
        logger.info("使用新的LLM服务架构生成可审核解说文案")
        if analyzer is None:
            raise RuntimeError("LLM 适配器不可用")
        condensed_subtitle = _condense_subtitle_content(subtitle_for_llm, prompt_category, temperature)
        narration_result = analyzer.generate_narration_copy(
            short_name=video_theme,
            plot_analysis=analysis_text,
            subtitle_content=condensed_subtitle,
            temperature=temperature,
            narration_language=narration_language,
            drama_genre=drama_genre,
            narration_word_count=narration_word_count,
        )
    except Exception as e:
        logger.warning(f"使用新LLM服务生成文案失败，回退到旧实现: {str(e)}")
        narration_result = generate_narration_copy_legacy(
            short_name=video_theme,
            plot_analysis=analysis_text,
            subtitle_content=subtitle_for_llm,
            api_key=text_api_key,
            model=text_model,
            base_url=text_base_url,
            temperature=temperature,
            provider=text_provider,
            narration_language=narration_language,
            drama_genre=drama_genre,
            narration_word_count=narration_word_count,
            prompt_category=prompt_category,
        )

    if narration_result.get("status") != "success":
        logger.error(f"解说文案正文生成失败: {narration_result.get('message')}")
        st.error(tr("Script generation failed check logs"))
        return None

    narration_copy = str(narration_result.get("narration_copy", "")).strip()
    if not narration_copy:
        logger.error("模型返回空解说文案正文")
        st.error(tr("Generated narration copy is empty"))
        return None

    return {
        "narration_copy": narration_copy,
        "plot_analysis": analysis_text,
        "subtitle_content": subtitle_content,
    }


def _auto_save_generated_script(script_items):
    """生成脚本后自动保存到 resource/scripts 并更新当前脚本路径。"""
    try:
        if not isinstance(script_items, list) or not script_items:
            return ""
        script_dir = utils.script_dir()
        timestamp = time.strftime("%Y-%m%d-%H%M%S")
        save_path = os.path.join(script_dir, f"{timestamp}.json")
        with open(save_path, "w", encoding="utf-8") as file:
            json.dump(script_items, file, ensure_ascii=False, indent=4)
        st.session_state['video_clip_json'] = script_items
        st.session_state['video_clip_json_path'] = save_path
        st.session_state['_switch_to_file_mode'] = True
        config.app["video_clip_json_path"] = save_path
        try:
            from app.utils import ui_state
            ui_state.save_ui_state({"video_clip_json_path": save_path})
        except Exception:
            pass
        logger.info(f"生成的剪辑脚本已自动保存: {save_path}")
        return save_path
    except Exception as exc:
        logger.warning(f"自动保存生成的剪辑脚本失败: {exc}")
        return ""


def _build_scene_context(video_paths, tr=lambda key: key):
    """可选的视觉镜头索引：镜头切点 + 关键帧摘要，帮助 LLM 挑选无台词高光画面。"""
    if not config.app.get("scene_index_enabled", False):
        return ""
    try:
        from app.services.scene_index import build_scene_index_text
        paths = _normalize_paths(video_paths)
        if not paths:
            return ""
        text = build_scene_index_text(
            paths,
            max_scenes=int(config.app.get("scene_index_max_scenes", 60) or 60),
            use_vision=bool(config.app.get("scene_index_use_vision", True)),
        )
        if not text:
            return ""
        return (
            "\n\n# 画面镜头索引（镜头时间 + 视觉摘要，可用于挑选无台词高光镜头/动作特写；"
            "时间戳仍必须从字幕内容中提取）\n" + text
        )
    except Exception as exc:
        logger.warning(f"构建画面镜头索引失败，将仅使用字幕: {exc}")
        return ""


def generate_script_short_sunmmary(
    params,
    subtitle_path,
    video_theme,
    temperature,
    tr=lambda key: key,
    plot_analysis=None,
    subtitle_content=None,
    enable_web_search: bool = False,
    video_paths=None,
    narration_language: str = "简体中文（中国）",
    narration_copy: str = "",
    drama_genre: str = "逆袭/复仇",
    original_sound_ratio: int = 30,
    prompt_category: str = SHORT_DRAMA_PROMPT_CATEGORY,
    search_keywords: str = SHORT_DRAMA_SEARCH_KEYWORDS,
    empty_title_message_key: str = "Please enter short drama name before web search",
    web_search_context_description: str = "短剧名称、人物关系、剧情背景和公开剧情梗概",
):
    """
    生成 短剧解说 视频脚本
    要求: 提供高质量短剧字幕
    适合场景: 短剧
    """
    progress_bar = st.empty()
    status_text = st.empty()
    stream_text = st.empty()
    stream_state = {
        "reasoning": "",
        "content": "",
        "last_update": 0.0,
    }

    def update_progress(progress: float, message: str = ""):
        progress_bar.progress(progress)
        status_text.text(_format_progress_status(progress, message, tr))

    def update_waiting(message: str = ""):
        progress_bar.empty()
        if message:
            status_text.text(message)
        else:
            status_text.empty()

    def update_stream_window(event):
        event = event or {}
        chunk_type = str(event.get("type") or "content")
        chunk_text = str(event.get("text") or "")
        if chunk_type == "done" or not chunk_text:
            return

        bucket = "reasoning" if chunk_type == "reasoning" else "content"
        stream_state[bucket] += chunk_text

        now = time.time()
        if now - stream_state["last_update"] < 0.12:
            return
        stream_state["last_update"] = now

        blocks = []
        if stream_state["reasoning"].strip():
            blocks.append(
                f"{tr('Model reasoning stream')}\n"
                f"{stream_state['reasoning'][-900:]}"
            )
        if stream_state["content"].strip():
            blocks.append(
                f"{tr('Model output preview')}\n"
                f"{stream_state['content'][-900:]}"
            )

        preview = "\n\n".join(blocks)[-1800:]
        escaped_preview = html.escape(preview)
        stream_text.markdown(
            f"""
            <div style="height:150px; overflow:hidden; border:1px solid #e5e7eb;
                        border-radius:8px; padding:10px 12px; background:#f8fafc;
                        color:#334155;">
              <div style="font-size:12px; font-weight:600; color:#64748b; margin-bottom:6px;">
                {html.escape(tr('LLM stream window title'))}
              </div>
              <pre style="white-space:pre-wrap; margin:0; font-size:12px; line-height:1.45;
                          font-family:ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;">{escaped_preview}</pre>
            </div>
            """,
            unsafe_allow_html=True,
        )

    try:
        with st.spinner(tr("Generating script...")):
            selected_video_paths = _normalize_paths(
                video_paths
                or getattr(params, "video_origin_paths", [])
                or getattr(params, "video_origin_path", "")
            )
            if not selected_video_paths:
                st.error(tr("Please select video file first"))
                return
            """
            1. 获取字幕
            """
            update_progress(30, tr("Parsing subtitles..."))
            # 判断字幕文件是否存在
            subtitle_paths = _normalize_paths(subtitle_path)
            missing_subtitle_paths = [path for path in subtitle_paths if not os.path.exists(path)]
            if not subtitle_paths or missing_subtitle_paths:
                st.error(tr("Subtitle file does not exist"))
                return

            """
            2. 分析字幕总结剧情 - 使用新的LLM服务架构
            """
            text_provider = config.app.get('text_llm_provider', 'gemini').lower()
            text_api_key = config.app.get(f'text_{text_provider}_api_key')
            text_model = config.app.get(f'text_{text_provider}_model_name')
            text_base_url = config.app.get(f'text_{text_provider}_base_url')

            # 读取字幕文件内容（无论使用哪种实现都需要）
            subtitle_content = str(subtitle_content or "").strip() or _build_combined_subtitle_content(
                subtitle_paths,
                selected_video_paths,
            )
            if not subtitle_content:
                st.error(tr("Subtitle file is empty or unreadable"))
                return

            analyzer = SubtitleAnalyzerAdapter(
                text_api_key,
                text_model,
                text_base_url,
                text_provider,
                prompt_category=prompt_category,
            )

            subtitle_for_llm, _cleaned_subtitle, exclude_ranges, exclude_note = _prepare_subtitle_with_exclusions(
                subtitle_content, selected_video_paths, analyzer
            )
            scene_suffix = _build_scene_context(selected_video_paths, tr)
            if exclude_note:
                scene_suffix = f"{exclude_note}\n\n{scene_suffix}" if scene_suffix else exclude_note
            condensed_core = _condense_subtitle_content(subtitle_for_llm, prompt_category, temperature)
            subtitle_content_for_llm = condensed_core + scene_suffix if scene_suffix else condensed_core

            narration_copy = str(narration_copy or "").strip()
            if not narration_copy:
                st.error(tr("Please generate and review narration copy first"))
                return

            if plot_analysis and str(plot_analysis).strip():
                logger.info("使用用户编辑后的剧情理解结果匹配剪辑脚本")
                analysis_result = {
                    "status": "success",
                    "analysis": str(plot_analysis).strip(),
                }
            else:
                plot_analysis_input = subtitle_content_for_llm
                if enable_web_search:
                    update_waiting(tr("Searching short drama with Tavily..."))
                    plot_analysis_input = _build_plot_analysis_input(
                        subtitle_content_for_llm,
                        short_name=video_theme,
                        enable_web_search=True,
                        tr=tr,
                        search_keywords=search_keywords,
                        empty_title_message_key=empty_title_message_key,
                        web_search_context_description=web_search_context_description,
                    )
                    if plot_analysis_input is None:
                        return
                try:
                    # 优先使用新的LLM服务架构
                    logger.info("使用新的LLM服务架构进行字幕分析")
                    update_waiting(tr("Analyzing subtitles with model..."))
                    analysis_result = analyzer.analyze_subtitle(plot_analysis_input)

                except Exception as e:
                    logger.warning(f"使用新LLM服务失败，回退到旧实现: {str(e)}")
                    # 回退到旧的实现
                    update_waiting(tr("Analyzing subtitles with model..."))
                    analysis_result = analyze_subtitle(
                        subtitle_content=plot_analysis_input,
                        api_key=text_api_key,
                        model=text_model,
                        base_url=text_base_url,
                        save_result=True,
                        temperature=temperature,
                        provider=text_provider,
                        prompt_category=prompt_category,
                    )
            """
            3. 根据用户审核后的文案匹配画面与时间戳
            """
            if analysis_result["status"] == "success":
                logger.info("字幕分析成功！")
                update_waiting()

                try:
                    logger.info("使用新的LLM服务架构将审核文案匹配到字幕画面")
                    update_waiting(tr("Matching narration copy to footage..."))
                    stream_text.info(tr("Waiting for model stream..."))
                    _chunk_max = int(config.app.get("llm_chunk_max_chars", 12000) or 12000)
                    narration_result = None
                    if config.app.get("llm_chunked_enabled", True) and len(_cleaned_subtitle) > _chunk_max:
                        narration_result = _match_script_chunked(
                            analyzer,
                            _cleaned_subtitle,
                            narration_copy,
                            scene_suffix,
                            _chunk_max,
                            short_name=video_theme,
                            plot_analysis=analysis_result["analysis"],
                            temperature=temperature,
                            narration_language=narration_language,
                            drama_genre=drama_genre,
                            original_sound_ratio=original_sound_ratio,
                        )
                    if not narration_result:
                        narration_result = analyzer.match_narration_copy_to_script(
                            short_name=video_theme,
                            plot_analysis=analysis_result["analysis"],
                            subtitle_content=subtitle_content_for_llm,
                            narration_copy=narration_copy,
                            temperature=temperature,
                            narration_language=narration_language,
                            drama_genre=drama_genre,
                            original_sound_ratio=original_sound_ratio,
                            stream_callback=update_stream_window,
                        )
                except Exception as e:
                    logger.warning(f"使用新LLM服务匹配画面失败，回退到旧实现: {str(e)}")
                    stream_text.info(tr("Streaming unavailable fallback waiting..."))
                    narration_result = match_narration_copy_to_script_legacy(
                        short_name=video_theme,
                        plot_analysis=analysis_result["analysis"],
                        subtitle_content=subtitle_content_for_llm,
                        narration_copy=narration_copy,
                        api_key=text_api_key,
                        model=text_model,
                        base_url=text_base_url,
                        temperature=temperature,
                        provider=text_provider,
                        narration_language=narration_language,
                        drama_genre=drama_genre,
                        original_sound_ratio=original_sound_ratio,
                        prompt_category=prompt_category,
                    )

                if narration_result["status"] == "success":
                    logger.info("\n剪辑脚本匹配成功！")
                    logger.info(narration_result["narration_script"])
                else:
                    logger.info(f"\n剪辑脚本匹配失败: {narration_result['message']}")
                    st.error(tr("Script generation failed check logs"))
                    st.stop()
            else:
                logger.error(f"分析失败: {analysis_result['message']}")
                st.error(tr("Script generation failed check logs"))
                st.stop()

            """
            4. 生成文案
            """
            logger.info("开始准备生成解说文案")

            # 结果转换为JSON字符串
            narration_script = narration_result["narration_script"]

            # 增强JSON解析，包含错误处理和修复
            narration_dict = parse_and_fix_json(narration_script)
            if narration_dict is None:
                st.error(tr("Generated narration JSON parse failed"))
                logger.error(f"JSON解析失败，原始内容: {narration_script}")
                st.stop()

            # 验证JSON结构
            if 'items' not in narration_dict:
                st.error(tr("Generated narration missing items field"))
                logger.error(f"JSON结构错误，缺少items字段: {narration_dict}")
                st.stop()

            narration_items = _normalize_narration_items_video_sources(
                narration_dict['items'],
                selected_video_paths,
            )
            if exclude_ranges:
                from app.services import op_detector as _op_detector
                narration_items, _op_removed = _op_detector.filter_script_items(narration_items, exclude_ranges)
                if _op_removed:
                    logger.info(f"已排除 {len(_op_removed)} 个落在片头曲/非剧情区间的片段")
                    try:
                        st.warning(
                            f"已自动排除 {len(_op_removed)} 个落在片头曲/非剧情区间（"
                            + "、".join(
                                f"{_op_detector.fmt_clock(r['start'])}-{_op_detector.fmt_clock(r['end'])}"
                                for r in exclude_ranges
                            )
                            + "）的片段"
                        )
                    except Exception:
                        pass
            narration_items, order_stats = normalize_script_item_order(narration_items)
            if order_stats.get("reordered") or order_stats.get("dropped") or order_stats.get("trimmed"):
                logger.info(
                    "已按时间顺序重排脚本片段: "
                    f"reordered={order_stats.get('reordered')}, "
                    f"trimmed={order_stats.get('trimmed')}, dropped={order_stats.get('dropped')}"
                )
            narration_items = _strip_planner_only_fields(narration_items)
            script = json.dumps(narration_items, ensure_ascii=False, indent=2)

            if script is None:
                st.error(tr("Script generation failed check logs"))
                st.stop()
            logger.success(f"剪辑脚本生成完成")
            if isinstance(script, list):
                st.session_state['video_clip_json'] = script
            elif isinstance(script, str):
                st.session_state['video_clip_json'] = json.loads(script)
            _auto_save_generated_script(st.session_state.get('video_clip_json'))
            update_progress(90, tr("Preparing output..."))

        time.sleep(0.1)
        progress_bar.progress(100)
        status_text.text(tr("Script generation completed!"))
        st.success(tr("Video script generated successfully"))

    except Exception as err:
        st.error(f"{tr('Generation error')}: {str(err)}")
        logger.exception(f"生成脚本时发生错误\n{traceback.format_exc()}")
    finally:
        time.sleep(2)
        progress_bar.empty()
        status_text.empty()
        stream_text.empty()


def _save_segmented_script(items, part_index):
    script_dir = utils.script_dir()
    os.makedirs(script_dir, exist_ok=True)
    timestamp = time.strftime("%Y-%m%d-%H%M%S")
    save_path = os.path.join(script_dir, f"{timestamp}_part{part_index}.json")
    with open(save_path, "w", encoding="utf-8") as file:
        json.dump(items, file, ensure_ascii=False, indent=4)
    return save_path


def _segmented_signature(
    subtitle_paths,
    video_paths,
    prompt_category,
    drama_genre,
    original_sound_ratio,
    target_duration_minutes,
    narration_word_count,
    part_count,
    narration_language,
    plot_analysis,
):
    raw = json.dumps(
        {
            "subtitle_paths": list(subtitle_paths or []),
            "video_paths": list(video_paths or []),
            "prompt_category": prompt_category,
            "drama_genre": drama_genre,
            "original_sound_ratio": int(original_sound_ratio or 0),
            "target_duration_minutes": float(target_duration_minutes or 0.0),
            "narration_word_count": int(narration_word_count or 0),
            "part_count": int(part_count or 0),
            "narration_language": narration_language,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.md5(raw.encode("utf-8")).hexdigest()


def _prepare_segmented_context(
    params,
    subtitle_path,
    video_theme,
    temperature,
    tr,
    plot_analysis=None,
    subtitle_content=None,
    video_paths=None,
    narration_language="简体中文（中国）",
    drama_genre="逆袭/复仇",
    original_sound_ratio=30,
    prompt_category=SHORT_DRAMA_PROMPT_CATEGORY,
    part_count=0,
    target_duration_minutes=0.0,
    narration_word_count=0,
    update_progress=None,
):
    """分段流程公共准备：读取字幕 -> 检测片头曲 -> 剧情分析 -> 按剧情架构拆段。"""
    from app.services import op_detector
    from app.services import story_segmenter

    def _progress(p, msg=""):
        if update_progress:
            try:
                update_progress(p, msg)
            except Exception:
                pass

    selected_video_paths = _normalize_paths(
        video_paths
        or getattr(params, "video_origin_paths", [])
        or getattr(params, "video_origin_path", "")
    )
    if not selected_video_paths:
        st.error(tr("Please select video file first"))
        return None

    subtitle_paths = _normalize_paths(subtitle_path)
    if not subtitle_paths or any(not os.path.exists(p) for p in subtitle_paths):
        st.error(tr("Subtitle file does not exist"))
        return None

    _progress(5, "读取字幕…")
    subtitle_content = str(subtitle_content or "").strip() or _build_combined_subtitle_content(
        subtitle_paths, selected_video_paths
    )
    if not subtitle_content:
        st.error(tr("Subtitle file is empty or unreadable"))
        return None

    text_provider = config.app.get("text_llm_provider", "gemini").lower()
    text_api_key = config.app.get(f"text_{text_provider}_api_key")
    text_model = config.app.get(f"text_{text_provider}_model_name")
    text_base_url = config.app.get(f"text_{text_provider}_base_url")
    analyzer = SubtitleAnalyzerAdapter(
        text_api_key, text_model, text_base_url, text_provider, prompt_category=prompt_category
    )

    _progress(10, "检测片头曲/非剧情区间…")
    subtitle_for_llm, cleaned_subtitle, exclude_ranges, exclude_note = _prepare_subtitle_with_exclusions(
        subtitle_content, selected_video_paths, analyzer
    )

    analysis_text = str(plot_analysis or "").strip() or str(
        st.session_state.get("segmented_plot_analysis") or ""
    ).strip()
    if not analysis_text:
        _progress(15, "分析整集剧情…")
        analysis_text = analyze_short_drama_plot(
            subtitle_paths,
            temperature,
            tr,
            subtitle_content=subtitle_for_llm,
            short_name=video_theme,
            video_paths=selected_video_paths,
            prompt_category=prompt_category,
        )
        if not analysis_text:
            return None
    try:
        st.session_state["segmented_plot_analysis"] = analysis_text
        st.session_state["segmented_plot_source"] = list(subtitle_paths)
    except Exception:
        pass

    _progress(22, "按剧情架构拆分段落…")
    try:
        video_duration = op_detector.probe_duration(selected_video_paths[0])
    except Exception:
        video_duration = 0.0
    ratio_pct = max(0, min(90, int(original_sound_ratio or 0)))
    target_minutes = float(target_duration_minutes or 0.0)
    # 分段数=0 时不再按“整集时长 ÷ 目标时长”机械推算，而是让 LLM 根据字幕分析剧情架构自行决定段数与切点
    parts = story_segmenter.split_story_arcs(
        cleaned_subtitle,
        llm_json_fn=analyzer.split_story_arcs,
        part_count=int(part_count or 0),
        video_duration=video_duration,
        target_duration_minutes=target_minutes,
    )
    if not parts:
        st.error("剧情分段失败：未能从字幕中切分出有效段落")
        return None

    if target_minutes > 0:
        seg_narration_minutes = target_minutes * (1 - ratio_pct / 100.0)
        base_words = int(round(seg_narration_minutes * 60 * 5))
    elif narration_word_count and int(narration_word_count) > 0:
        base_words = int(narration_word_count)
    else:
        base_words = 0

    signature = _segmented_signature(
        subtitle_paths,
        selected_video_paths,
        prompt_category,
        drama_genre,
        original_sound_ratio,
        target_minutes,
        narration_word_count,
        part_count,
        narration_language,
        analysis_text,
    )
    return {
        "selected_video_paths": selected_video_paths,
        "subtitle_paths": subtitle_paths,
        "analyzer": analyzer,
        "subtitle_for_llm": subtitle_for_llm,
        "cleaned_subtitle": cleaned_subtitle,
        "exclude_ranges": exclude_ranges,
        "exclude_note": exclude_note,
        "analysis_text": analysis_text,
        "video_duration": video_duration,
        "ratio_pct": ratio_pct,
        "target_minutes": target_minutes,
        "parts": parts,
        "base_words": base_words,
        "signature": signature,
        "sig_hash": signature[:8],
        "prompt_category": prompt_category,
        "narration_language": narration_language,
        "drama_genre": drama_genre,
        "original_sound_ratio": original_sound_ratio,
    }


def _part_word_count(ctx, part):
    part_dur = max(1.0, float(part.get("end", 0)) - float(part.get("start", 0)))
    source_cap = int(round((part_dur / 60.0) * 60 * (1 - ctx["ratio_pct"] / 100.0) * 5))
    if ctx["base_words"] > 0:
        # 段落原片本身太短时，文案字数不能超过该段原片能承载的解说量
        words = min(ctx["base_words"], source_cap) if source_cap > 0 else ctx["base_words"]
    else:
        words = source_cap
    return max(60, min(3000, words))


def _build_part_plot(ctx, part, words):
    from app.services import story_segmenter

    target_minutes = ctx["target_minutes"]
    ratio_pct = ctx["ratio_pct"]
    part_plot = ctx["analysis_text"] + "\n\n" + story_segmenter.format_part_header(part)
    if target_minutes > 0:
        seg_narration_minutes = target_minutes * (1 - ratio_pct / 100.0)
        part_plot += (
            f"\n\n【本段目标】本段成片目标时长约 {target_minutes:g} 分钟（这是软目标，可上下浮动，"
            f"按剧情自然节奏浮动约 15%~25% 即可，不要硬凑时长）；原片占比约 {ratio_pct}%（同样允许适当浮动）；"
            f"解说文案约 {words} 字（约 {seg_narration_minutes:.1f} 分钟配音）。"
            "请按这个目标安排本段的解说与原声片段，时长和占比合理浮动即可。"
        )
    part_plot += "\n\n注意：只围绕本段剧情生成解说文案和剪辑脚本，时间戳必须落在本段范围内，不要涉及本段之外的剧情。"
    return part_plot


def _generate_part_copy(ctx, part, idx, video_theme, temperature, tr=None):
    """按单段字幕生成该段解说文案；返回 (part_copy, words) 或 (None, words)。"""
    from app.services import story_segmenter

    words = _part_word_count(ctx, part)
    part_start = float(part.get("start", 0))
    part_end = float(part.get("end", 0))
    part_subtitle = story_segmenter.slice_subtitle_content(ctx["cleaned_subtitle"], part_start, part_end)
    if not part_subtitle.strip():
        logger.warning(f"第 {idx} 段字幕为空，跳过文案生成")
        return None, words
    part_subtitle_for_llm = (
        f"{ctx['exclude_note']}\n\n{part_subtitle}" if ctx["exclude_note"] else part_subtitle
    )
    part_plot = _build_part_plot(ctx, part, words)
    copy_res = ctx["analyzer"].generate_narration_copy(
        short_name=video_theme,
        plot_analysis=part_plot,
        subtitle_content=part_subtitle_for_llm,
        temperature=temperature,
        narration_language=ctx["narration_language"],
        drama_genre=ctx["drama_genre"],
        narration_word_count=words,
    )
    if copy_res.get("status") != "success" or not str(copy_res.get("narration_copy", "")).strip():
        logger.warning(f"第 {idx} 段文案生成失败: {copy_res.get('message')}")
        return None, words
    return str(copy_res["narration_copy"]).strip(), words


def generate_segmented_narration_copies(
    params,
    subtitle_path,
    video_theme,
    temperature,
    tr=lambda key: key,
    plot_analysis=None,
    subtitle_content=None,
    video_paths=None,
    narration_language: str = "简体中文（中国）",
    drama_genre: str = "逆袭/复仇",
    original_sound_ratio: int = 30,
    prompt_category: str = SHORT_DRAMA_PROMPT_CATEGORY,
    part_count: int = 0,
    target_duration_minutes: float = 0.0,
    narration_word_count: int = 0,
):
    """第一步：根据字幕按剧情架构拆段，并为每一段生成解说文案（可先审核修改，再生成剪辑脚本）。"""
    progress_bar = st.empty()
    status_text = st.empty()

    def update_progress(progress, message=""):
        try:
            progress_bar.progress(min(100.0, max(0.0, float(progress))))
            status_text.text(_format_progress_status(progress, message, tr))
        except Exception:
            pass

    try:
        ctx = _prepare_segmented_context(
            params,
            subtitle_path,
            video_theme,
            temperature,
            tr,
            plot_analysis=plot_analysis,
            subtitle_content=subtitle_content,
            video_paths=video_paths,
            narration_language=narration_language,
            drama_genre=drama_genre,
            original_sound_ratio=original_sound_ratio,
            prompt_category=prompt_category,
            part_count=part_count,
            target_duration_minutes=target_duration_minutes,
            narration_word_count=narration_word_count,
            update_progress=update_progress,
        )
        if not ctx:
            return []

        copies = []
        total_parts = len(ctx["parts"])
        for idx, part in enumerate(ctx["parts"], 1):
            update_progress(
                25 + 70.0 * (idx - 1) / max(1, total_parts),
                f"第 {idx}/{total_parts} 段《{part.get('title', '')}》生成解说文案…",
            )
            part_copy, words = _generate_part_copy(ctx, part, idx, video_theme, temperature, tr)
            if not part_copy:
                continue
            item = {
                "part": idx,
                "title": part.get("title") or f"第{idx}段",
                "start": float(part.get("start", 0)),
                "end": float(part.get("end", 0)),
                "summary": part.get("summary") or "",
                "narration_copy": part_copy,
                "word_count": words,
                "target_duration_minutes": ctx["target_minutes"],
                "original_sound_ratio": ctx["ratio_pct"],
                "signature": ctx["signature"],
                "sig_hash": ctx["sig_hash"],
            }
            copies.append(item)
            try:
                st.session_state[f"seg_copy_{ctx['sig_hash']}_{idx}"] = part_copy
            except Exception:
                pass

        if copies:
            st.session_state["segmented_copies"] = copies
            st.session_state["segmented_signature"] = ctx["signature"]
            update_progress(100, "分段解说文案生成完成")
            st.success(
                f"已按剧情架构生成 {len(copies)} 段解说文案，可以先审核/修改每段文案，再点「生成剪辑脚本」逐段生成脚本"
            )
        else:
            st.error("分段解说文案全部生成失败，请查看日志")
        return copies
    except Exception as err:
        st.error(f"{tr('Generation error')}: {str(err)}")
        logger.exception(f"分段生成解说文案时发生错误\n{traceback.format_exc()}")
        return []
    finally:
        time.sleep(1.5)
        try:
            progress_bar.empty()
            status_text.empty()
        except Exception:
            pass


def generate_segmented_scripts(
    params,
    subtitle_path,
    video_theme,
    temperature,
    tr=lambda key: key,
    plot_analysis=None,
    subtitle_content=None,
    video_paths=None,
    narration_language: str = "简体中文（中国）",
    drama_genre: str = "逆袭/复仇",
    original_sound_ratio: int = 30,
    prompt_category: str = SHORT_DRAMA_PROMPT_CATEGORY,
    part_count: int = 0,
    target_duration_minutes: float = 0.0,
    narration_word_count: int = 0,
    segmented_copies=None,
):
    """第二步：使用每段解说文案（优先用用户审核/修改过的分段文案），逐段生成剪辑脚本。

    如果还没有分段文案，会先自动按字幕生成每段文案再继续匹配脚本。
    """
    from app.services import op_detector
    from app.services import story_segmenter

    progress_bar = st.empty()
    status_text = st.empty()

    def update_progress(progress, message=""):
        try:
            progress_bar.progress(min(100.0, max(0.0, float(progress))))
            status_text.text(_format_progress_status(progress, message, tr))
        except Exception:
            pass

    try:
        ctx = _prepare_segmented_context(
            params,
            subtitle_path,
            video_theme,
            temperature,
            tr,
            plot_analysis=plot_analysis,
            subtitle_content=subtitle_content,
            video_paths=video_paths,
            narration_language=narration_language,
            drama_genre=drama_genre,
            original_sound_ratio=original_sound_ratio,
            prompt_category=prompt_category,
            part_count=part_count,
            target_duration_minutes=target_duration_minutes,
            narration_word_count=narration_word_count,
            update_progress=update_progress,
        )
        if not ctx:
            return []

        # 优先复用当前分段文案（含用户在文本框中修改后的版本）
        stored_copies = segmented_copies or st.session_state.get("segmented_copies") or []
        copy_by_part = {}
        sig_matches = bool(segmented_copies) or st.session_state.get("segmented_signature") == ctx["signature"]
        if sig_matches:
            for c in stored_copies:
                try:
                    part_no = int(c.get("part") or 0)
                except (TypeError, ValueError):
                    part_no = 0
                if part_no <= 0:
                    continue
                edited_key = f"seg_copy_{ctx['sig_hash']}_{part_no}"
                edited = st.session_state.get(edited_key)
                text = (edited if isinstance(edited, str) and edited.strip() else str(c.get("narration_copy") or "")).strip()
                if text:
                    copy_by_part[part_no] = text
        if copy_by_part:
            logger.info(f"复用已有分段解说文案: {len(copy_by_part)} 段")
        else:
            update_progress(24, "尚未生成分段文案，先按字幕生成每段文案…")

        results = []
        total_parts = len(ctx["parts"])
        for idx, part in enumerate(ctx["parts"], 1):
            part_start = float(part.get("start", 0))
            part_end = float(part.get("end", 0))
            part_minutes = max(1.0, part_end - part_start) / 60.0
            words = _part_word_count(ctx, part)
            update_progress(
                25 + 65.0 * (idx - 1) / max(1, total_parts),
                f"第 {idx}/{total_parts} 段《{part.get('title', '')}》生成剪辑脚本…",
            )
            part_subtitle = story_segmenter.slice_subtitle_content(ctx["cleaned_subtitle"], part_start, part_end)
            if not part_subtitle.strip():
                logger.warning(f"第 {idx} 段字幕为空，跳过")
                continue
            part_subtitle_for_llm = (
                f"{ctx['exclude_note']}\n\n{part_subtitle}" if ctx["exclude_note"] else part_subtitle
            )
            part_copy = copy_by_part.get(idx)
            if not part_copy:
                part_copy, words = _generate_part_copy(ctx, part, idx, video_theme, temperature, tr)
                if not part_copy:
                    continue
            part_plot = _build_part_plot(ctx, part, words)

            try:
                match_kwargs = dict(
                    short_name=video_theme,
                    plot_analysis=part_plot,
                    temperature=temperature,
                    narration_language=narration_language,
                    drama_genre=drama_genre,
                    original_sound_ratio=original_sound_ratio,
                )
                _chunk_max = int(config.app.get("llm_chunk_max_chars", 12000) or 12000)
                match_res = None
                if config.app.get("llm_chunked_enabled", True) and len(part_subtitle_for_llm) > _chunk_max:
                    match_res = _match_script_chunked(
                        analyzer=ctx["analyzer"],
                        subtitle_content=part_subtitle,
                        narration_copy=part_copy,
                        scene_suffix="",
                        max_chars=_chunk_max,
                        **match_kwargs,
                    )
                if not match_res:
                    match_res = ctx["analyzer"].match_narration_copy_to_script(
                        subtitle_content=part_subtitle_for_llm,
                        narration_copy=part_copy,
                        **match_kwargs,
                    )
            except Exception as exc:
                logger.warning(f"第 {idx} 段匹配脚本失败: {exc}")
                continue
            if match_res.get("status") != "success":
                logger.warning(f"第 {idx} 段匹配失败: {match_res.get('message')}")
                continue
            data = parse_and_fix_json(match_res.get("narration_script") or "")
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list) or not items:
                continue
            items = _normalize_narration_items_video_sources(items, ctx["selected_video_paths"])
            if ctx["exclude_ranges"]:
                items, _ = op_detector.filter_script_items(items, ctx["exclude_ranges"])
            # 限制在本段范围内（LLM 偶尔越界）
            bounded = []
            for it in items:
                rng = op_detector._parse_ts_range(it.get("timestamp", ""))
                if rng:
                    s, e = rng
                    s = max(part_start, s)
                    e = min(part_end, e)
                    if e - s < 0.8:
                        continue
                    it["timestamp"] = f"{op_detector.fmt_clock(s)}-{op_detector.fmt_clock(e)}"
                bounded.append(it)
            items = bounded
            if not items:
                continue
            items, _stats = normalize_script_item_order(items)
            items = _strip_planner_only_fields(items)
            script_path = _save_segmented_script(items, idx)
            results.append({
                "part": idx,
                "title": part.get("title") or f"第{idx}段",
                "start": part_start,
                "end": part_end,
                "summary": part.get("summary") or "",
                "narration_copy": part_copy,
                "script_path": script_path,
                "items": items,
                "word_count": words,
                "target_duration_minutes": ctx["target_minutes"],
                "original_sound_ratio": ctx["ratio_pct"],
            })

        if results:
            st.session_state["segmented_scripts"] = results
            update_progress(100, "剧情分段脚本生成完成")
            st.success(f"已按剧情架构生成 {len(results)} 段剪辑脚本，可逐段或一键批量生成视频")
        else:
            st.error("剧情分段脚本全部生成失败，请查看日志")
        return results
    except Exception as err:
        st.error(f"{tr('Generation error')}: {str(err)}")
        logger.exception(f"分段生成脚本时发生错误\n{traceback.format_exc()}")
        return []
    finally:
        time.sleep(1.5)
        try:
            progress_bar.empty()
            status_text.empty()
        except Exception:
            pass
