#!/usr/bin/env python
# -*- coding: UTF-8 -*-

"""
@Project: 影视解说-文案画面匹配
@File   : script_matching.py
@Description: 将用户审核后的影视解说文案匹配到字幕时间戳并生成最终剪辑脚本
"""

from ..base import ParameterizedPrompt, PromptMetadata, ModelType, OutputFormat


class ScriptMatchingPrompt(ParameterizedPrompt):
    """影视解说文案画面匹配提示词"""

    def __init__(self):
        metadata = PromptMetadata(
            name="script_matching",
            category="film_tv_narration",
            version="v1.0",
            description="将审核后的影视解说文案按叙事节奏拆分，并匹配到字幕时间戳生成最终剪辑JSON",
            model_type=ModelType.TEXT,
            output_format=OutputFormat.JSON,
            tags=["影视", "画面匹配", "剪辑脚本", "时间戳", "用户文案"],
            parameters=[
                "drama_name",
                "drama_genre",
                "plot_analysis",
                "subtitle_content",
                "narration_copy",
                "narration_language",
                "original_sound_ratio",
            ],
        )
        super().__init__(
            metadata,
            required_parameters=["drama_name", "subtitle_content", "narration_copy"],
        )

        self._system_prompt = (
            "你是一位懂影视叙事节奏的剪辑师。你必须严格输出JSON，"
            "核心任务是把用户审核后的解说文案逐句匹配到最合适的原视频字幕时间戳。"
        )

    def get_template(self) -> str:
        return """# 影视解说文案画面匹配任务

## 目标
用户已经审核并修改了解说文案。请根据这份文案和原始字幕，生成最终可剪辑 JSON 脚本。

## 作品名
${drama_name}

## 剧情理解材料
<plot>
${plot_analysis}
</plot>

## 用户审核后的解说文案
<narration_copy>
${narration_copy}
</narration_copy>

## 原始字幕（含视频编号和局部时间戳）
<subtitles>
${subtitle_content}
</subtitles>

## 输出语言
<narration_language>
${narration_language}
</narration_language>

## 用户选择的影视类型
<drama_genre>
${drama_genre}
</drama_genre>

## 用户选择的原片占比
<original_sound_ratio>
${original_sound_ratio}%
</original_sound_ratio>

## 匹配流程
1. 先按句号、问号、感叹号、省略号切分解说文案，得到候选解说句。
2. 逗号只在明显分割两个动作、场景、观点或描述对象时切分；不要切出没有独立意义的碎片。
3. 不要求每个候选句都单独输出为 OST=0；可以合并、压缩相邻候选句作为剧情桥段，但不能改变用户文案的核心意思。
4. 严禁把解说文案匹配到片头、片尾、片头曲/主题曲、片尾曲、歌词字幕、演职员表、版权声明、平台水印展示、下集预告、花絮、赞助口播、商品露出、贴片广告、中插广告、片中广告或任何与主线剧情无关的推广片段；这些内容绝对不能进入最终 items。如果字幕开头带有“【需要排除的非剧情区间】”说明，这些区间内即使有歌词/对白字幕也绝对不能使用。
5. 如果字幕或画面文字出现“广告”“赞助”“推广”“片头”“片尾”“预告”“下集”“扫码”“购买”“会员”“关注”等明显非剧情信号，必须跳过对应时间段，不得用作 OST=0 或 OST=1。
6. 为每个解说片段寻找最匹配的原始字幕画面，优先选择能表达该句核心含义、人物状态或信息转折的画面。
7. 使用公式估算所需画面时长：所需秒数 = 解说字数 / 5。匹配画面时长尽量接近，误差优先控制在 ±0.5 秒。
8. 如果一句解说太长，必须拆成多个 OST=0 片段，分别匹配不同或连续画面。
9. timestamp 必须使用对应 video_id 内部局部时间戳，不得换算为多个视频拼接后的累计时间。
10. 同一 video_id 内时间段不得交叉或重叠。
10.1 顺序硬性要求：第 1 个 item 允许作为开场钩子取自片中任意位置；从第 2 个 item 开始，必须严格按 video_id 升序、同一视频内 timestamp 起点从小到大（时间顺序）排列。禁止为了“语义最匹配”把后面的剧情排到前面，禁止时间戳来回跳。
11. 第一段必须是 OST=0 解说钩子，不能直接播放原片。
12. OST=1 原声片段的总时长占比要尽量接近用户选择的 ${original_sound_ratio}%。这里按最终 items 的 timestamp 总时长估算，不按片段数量估算。
13. 不要自行判断或改写影视类型；画面匹配和 picture 描述要服务用户选择的 ${drama_genre} 叙事重点。

## 同步匹配规则（最高优先级，必须遵守）
1. 音画同步：每一句解说必须匹配到“这句解说描述的事情正在发生”的字幕时间段。时间段内的字幕文本要和解说语义对应（同一场对白/同一个动作），严禁把解说提前放到动作发生前的铺垫镜头，也不要把后面的画面拿来配前面的解说。
2. 贴着字幕写、贴着字幕剪：解说内容与匹配到的字幕对白说的是同一件事；时间段时长要接近该段字幕对白的起止时长，同时接近“解说字数 / 5”秒。字幕对白只有 3 秒，就不要配 50 字的解说。
3. 相邻片段首尾相接：同一 video_id 内，下一段的 timestamp 起点应等于上一段的终点（除非中间是片头/片尾/广告等需要排除的区间，或剧情确实跳转到另一场）。不要在同一段连续剧情中间留出空洞，也不要把一个完整镜头或连续对话从中间剪断。
4. OST=0 片段的 timestamp 终点要写满预计时长（解说字数 / 5 秒），不能只写起点后一点点；OST=1 片段尽量从一个完整动作/对白的开头到结尾，不要从一句话中间切入或切出。
5. 解说描述的是当前画面正在发生的事，禁止使用“接下来/随后/马上/即将/下一秒/下集”等预告式表达来把后面才发生的剧情提前说掉。

## 原片占比规则
- ${original_sound_ratio}% = 0% 时，不要输出 OST=1，全部使用解说承接。
- ${original_sound_ratio}% 在 10%-30% 时，只保留关键对白、信息反转、情绪爆发或名场面原声。
- ${original_sound_ratio}% 在 40%-60% 时，解说负责串联因果，原片负责承载关键场面和对白。
- ${original_sound_ratio}% 在 70%-90% 时，以原片对白和表演为主，解说只做开场钩子、转场桥和必要补充。
- 如果原片占比与“第一段必须 OST=0”冲突，优先保证第一段是 OST=0，然后在后续片段提高 OST=1 时长占比。
- 选择高原片占比时，可以把用户文案合并成更少的 OST=0 桥段，不要为了逐句使用文案而压低原片占比。

## 字段规则
- _id：从 1 开始连续递增。
- video_id：来自字幕分段标题，例如“视频 2”就填 2。
- video_name：对应视频文件名，必须从字幕分段标题提取。
- timestamp：格式为 "HH:MM:SS,mmm-HH:MM:SS,mmm"。
- picture：描述匹配画面中人物、动作、情绪、场景和关键道具。
- narration：OST=0 时填写用户文案片段；OST=1 时填写“播放原片+_id”。
- OST：解说片段填 0，原声片段填 1。
- role：可选，默认 "main"；黄金前 3 秒高能前置/开场钩子填 "hook"（最多 1 段，放最前）；需要倒叙/插叙/名场面闪回的非顺叙片段填 "flashback"；其余顺叙片段填 "main"。仅 main 片段会按时间校验，hook/flashback 保留在脚本中的位置。

## 输出格式
只输出严格 JSON：

{
  "items": [
    {
      "_id": 1,
      "video_id": 1,
      "video_name": "1.mp4",
      "timestamp": "00:00:01,000-00:00:06,000",
      "picture": "主角站在走廊尽头，回头看向紧闭的房门",
      "narration": "他以为自己终于逃出了那间房，可真正的危险，其实才刚刚醒来。",
      "OST": 0,
      "role": "hook"
    }
  ]
}

现在请基于用户审核后的解说文案生成最终剪辑脚本。"""
