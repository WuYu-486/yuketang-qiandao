# -*- coding: utf-8 -*-
"""可选的“AI 作答”模块。

雨课堂已经不再向学生端下发课内题的正确答案（presentation 接口里的
answers 字段是空的），所以本地拿不到答案时，可以把题干和选项交给大模型
生成一份答案。

默认不启用：只有 config.json 里 answer.source 设成 "ai" / "auto"，
并且能找到 API Key（config.json、环境变量或 dashscope_key.txt）时才会
被调用。任何一步失败都只是返回 None，由上层记录成“跳过作答”，
不会打断整个监听。

接口部分是 OpenAI 兼容的 /chat/completions，默认按 DeepSeek 配置，
也可以用 config.json 里的 answer.base_url / answer.model 换成别的服务。
"""

import json
import re
import time

import requests


class AnswerTimeExpired(Exception):
    """题目作答时间已结束，不再请求大模型。"""


class _Reply:
    """只保留状态码和响应文本的最小响应对象。

    requests 默认要等响应体全部收完才返回。有些网关在模型思考期间会隔一阵
    子挤一点数据过来，单次 socket 读超时（timeout 的第二个数字）永远触发
    不了，一个请求能拖好几分钟；课内题等不起这种情况。所以这里改成流式读取，
    按总时长主动断开，再返回一个仍然带 status_code / text / json() 的对象。
    """

    def __init__(self, status_code, text):
        self.status_code = status_code
        self.text = text

    def json(self):
        return json.loads(self.text)


# 这些异常属于网络层的临时故障，值得原样重试一次
_RETRYABLE_ERRORS = (
    requests.exceptions.Timeout,
    requests.exceptions.ConnectionError,
    requests.exceptions.ChunkedEncodingError,
)


def _post_json(url, headers, payload, timeout):
    """POST，并给“连接 + 上传 + 等响应 + 下载响应体”设一个总时长上限。"""
    read_timeout = max(0.2, float(timeout))
    started = time.monotonic()
    res = requests.post(
        url, headers=headers, json=payload,
        timeout=(min(10.0, read_timeout), read_timeout), stream=True)
    try:
        chunks = []
        for chunk in res.iter_content(64 * 1024):
            # 先查总时长再处理数据：有的网关会一直发空 keep-alive 块，
            # 不能因为 chunk 为空就跳过超时检查。
            if time.monotonic() - started > read_timeout:
                raise requests.exceptions.ReadTimeout(
                    f"响应总时长超过 {read_timeout:.0f} 秒")
            if chunk:
                chunks.append(chunk)
        text = b"".join(chunks).decode("utf-8", "replace")
        return _Reply(res.status_code, text)
    finally:
        res.close()


PROBLEM_TYPE_NAMES = {
    1: "单选题",
    2: "多选题",
    3: "投票题",
    4: "填空题",
    5: "主观题",
    6: "判断题",
}

_TAG_RE = re.compile(r"<[^>]+>")
_JSON_RE = re.compile(r"\{.*\}", re.S)
_IMG_RE = re.compile(r"<img[^>]*src\s*=\s*[\"']?([^\"'\s>]+)", re.I)


def plain_text(value):
    """把带 HTML 标签的题干 / 选项压成一行可读文本"""
    if value is None:
        return ""
    text = str(value)
    text = _TAG_RE.sub(" ", text)
    text = (text.replace("&nbsp;", " ")
                .replace("&amp;", "&")
                .replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&quot;", '"'))
    return re.sub(r"\s+", " ", text).strip()


def option_items(problem):
    """把题目里的选项整理成 [(key, 文本)]，key 原样保留"""
    items = []
    for index, option in enumerate(problem.get("options") or []):
        if isinstance(option, dict):
            key = option.get("key")
            if key is None:
                key = option.get("Key")
            if key is None:
                key = index
            body = option.get("value")
            if body is None:
                body = option.get("text")
            if body is None:
                body = option.get("content")
            items.append((str(key), plain_text(body)))
        else:
            items.append((str(index), plain_text(option)))
    return items


def blank_count(problem):
    blanks = problem.get("blanks")
    if isinstance(blanks, list) and blanks:
        return len(blanks)
    return 1


def extract_image_urls(problem):
    """找出题干 / 选项里引用的图片地址，按出现顺序去重"""
    texts = [problem.get("body")]
    for option in problem.get("options") or []:
        if isinstance(option, dict):
            texts.append(option.get("value") or option.get("text") or option.get("content"))
        else:
            texts.append(option)

    urls = []
    for text in texts:
        if not text:
            continue
        for match in _IMG_RE.finditer(str(text)):
            url = match.group(1).strip()
            if url:
                urls.append(url)

    # 有的版本把图片单独放在这些字段里
    for field in ("pics", "images", "image", "pic"):
        value = problem.get(field)
        for item in (value if isinstance(value, list) else [value]):
            if isinstance(item, dict):
                item = (item.get("url") or item.get("src")
                        or item.get("pic") or item.get("value"))
            if isinstance(item, str) and item.strip():
                urls.append(item.strip())

    seen, result = set(), []
    for url in urls:
        if url not in seen:
            seen.add(url)
            result.append(url)
    return result


def build_messages(problem, images=None):
    """拼出给大模型的提示词；images 是已经准备好的图片 data URL 列表

    规则放在选项之后（提示词末尾的约束更容易被遵守），每种题型都给出
    具体的输出示例，避免模型把“选项标识”写成选项文字或带装饰的写法。
    """
    problem_type = int(problem.get("problemType") or 0)
    type_name = PROBLEM_TYPE_NAMES.get(problem_type, "其它题型")

    lines = [f"题型：{type_name}", f"题干：{plain_text(problem.get('body'))}"]
    options = option_items(problem)
    keys_text = "、".join(str(key) for key, _ in options)
    if options:
        lines.append("选项：")
        for key, text in options:
            lines.append(f"  {key}: {text or '（内容见图片）'}")

    need_pick = '不确定时选最可能的，不要留空、不要回答"不知道"。'

    if problem_type == 5:            # 主观题
        lines += ["作答要求：直接写出简短、正确的答案。",
                  need_pick,
                  '输出格式：{"answers": ["你的答案"]}']
    elif problem_type == 4:          # 填空题：每个空一个字符串，按空序排列
        count = blank_count(problem)
        lines.append(f"作答要求：题干里的空按从左到右的顺序作答，共 {count} 个空；"
                     f"answers 的个数必须等于 {count}。")
        if options:
            lines += [f"本题给出了选项（{keys_text}）：",
                      "- 每个空与选项一一对应时，answers 里只放选项标识，"
                      '例如 {"answers": ["A", "C", "B"]}；',
                      "- 只有题目明确要求填文字/数字/公式时，才放内容本身，"
                      '例如 {"answers": ["增大", "5"]}。',
                      "选项标识按题目给出的写法（可能是字母、编号或 T/F 等），不要写选项原文。"]
        else:
            lines += ["answers 里放每个空的内容本身（文字/数字/公式），"
                      '例如 {"answers": ["增大", "5"]}；不要写“第1空”这类提示，'
                      "不要带序号、括号或句号。"]
        lines.append(need_pick)
    elif options:
        if problem_type in (2, 3):   # 多选 / 投票
            lines += [f"作答要求：选出所有正确选项，只写选项标识（{keys_text}）。",
                      '输出格式：{"answers": ["A", "C"]}',
                      "要求：每个标识单独一个字符串，不要连写成一个（不要写 \"AC\"）；"
                      "answers 里只能是标识本身，不要写选项原文。",
                      "多选少选都算错，正确项要全部列出。" + need_pick]
        else:                        # 单选 / 判断
            lines += [f"作答要求：从选项标识（{keys_text}）里选出一个最可能的正确答案。",
                      '输出格式：{"answers": ["B"]}',
                      "要求：只写标识本身，不要带括号、句号、引号、“答案：”，也不要写选项原文。",
                      need_pick]
    else:
        lines += ["作答要求：直接写出你最可能的答案。",
                  need_pick,
                  '输出格式：{"answers": ["你的答案"]}']

    system = ("你是一名正在上课的成绩优秀的大学生，正在作答老师下发的课内题。"
              "严格按用户消息给出的输出格式作答："
              "任何情况下都只输出一个 JSON 对象，不要解释、不要复述题目、"
              "不要输出推理过程、不要用 Markdown 代码块，JSON 前后不加任何文字。")
    text = "\n".join(lines)

    if images:
        # 有图片时用多模态格式：一段文字 + 若干图片
        system += ("题干或选项里的图片已经一并给你，请结合图片内容作答；"
                   "如果选项只出现在图片里，按图片中的选项标识作答。")
        content = [{"type": "text", "text": text}]
        content += [{"type": "image_url", "image_url": {"url": image}} for image in images]
        user_message = {"role": "user", "content": content}
    else:
        user_message = {"role": "user", "content": text}
    return [{"role": "system", "content": system}, user_message]


def parse_json_object(text):
    """从模型输出里抠出 JSON 对象，容忍 ```json 代码块和多余解释"""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`")
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:]
    try:
        return json.loads(cleaned)
    except Exception:
        pass
    match = _JSON_RE.search(text)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except Exception:
        return None


_QUOTA_HINTS = ("arrearage", "quota", "balance", "insufficient",
                "exceeded", "arrears", "额度", "余额", "欠费")


def _provider_unavailable(status, text):
    """这次失败是否值得换一家服务商再试（额度/鉴权/限流/服务端故障）。"""
    if status in (401, 402, 403, 429) or status >= 500:
        return True
    if status == 400:
        low = (text or "").lower()
        return any(word in low for word in _QUOTA_HINTS)
    return False


def _solve_with_provider(problem, api_key, base_url, model, timeout,
                         images, deadline, reasoning_effort):
    """向单个服务商要答案。

    返回 (answers, note, provider_error)。answers 为 None 时 note 是原因；
    provider_error 表示这次失败换备用服务商可能成功。
    """
    url = (base_url or "https://api.deepseek.com/v1").rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    effort = str(reasoning_effort or "").strip().lower()
    if effort not in ("low", "high", "max"):
        effort = ""

    def post_once(with_images, json_mode=True):
        call_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise AnswerTimeExpired()
            call_timeout = max(0.2, min(float(timeout), remaining))
        payload = {
            "model": model,
            "messages": build_messages(problem, with_images),
            "temperature": 0.2,
        }
        if effort:
            payload["reasoning_effort"] = effort
        if json_mode:
            # 让接口层强制输出 JSON，模型就没法在前后加解释
            payload["response_format"] = {"type": "json_object"}
        return _post_json(url, headers, payload, call_timeout)

    def post(with_images, json_mode=True):
        """网络临时故障时重试一次；仍失败就交给上层处理。"""
        for attempt in range(2):
            try:
                return post_once(with_images, json_mode)
            except AnswerTimeExpired:
                raise
            except _RETRYABLE_ERRORS as e:
                if attempt == 1:
                    raise
                if deadline is not None and deadline - time.time() <= 2:
                    raise
                print(f"[AI] 大模型请求失败（{type(e).__name__}），1 秒后重试一次")
                time.sleep(1)
        raise RuntimeError("大模型请求重试后仍然失败")

    note_suffix = ""
    try:
        res = post(images if images else None)
        if res.status_code >= 400:
            # 有些服务不支持 response_format，去掉这个参数再试一次
            res = post(images if images else None, json_mode=False)
        if res.status_code >= 400 and images:
            # 模型 / 接口不接受图片时退回纯文字，至少别把这道题整个丢掉
            note_suffix = "，图片没被接受已按纯文字作答"
            res = post(None, json_mode=False)
    except AnswerTimeExpired:
        return None, "答题时间已结束", False
    except Exception as e:
        if deadline is not None and time.time() >= deadline:
            return None, "答题时间已结束", False
        return None, f"请求大模型失败：{type(e).__name__}: {e}", True

    if res.status_code >= 400:
        return (None,
                f"大模型返回 HTTP {res.status_code}：{res.text[:160]}",
                _provider_unavailable(res.status_code, res.text))
    try:
        message = res.json()["choices"][0]["message"]
    except Exception:
        return None, "大模型的响应格式看不懂", False
    # 推理型模型偶尔把内容放在 reasoning_content 里
    content = message.get("content") or message.get("reasoning_content") or ""

    data = parse_json_object(content)
    if not isinstance(data, dict):
        return None, "大模型没有返回可用的 JSON", False
    answers = data.get("answers")
    if answers is None:
        answers = data.get("answer")
    if answers is None:
        return None, "大模型返回的 JSON 里没有 answers 字段", False
    if not isinstance(answers, list):
        answers = [answers]
    return answers, f"AI 作答（{model}{note_suffix}）", False


def solve_problem(problem, api_key, base_url, model, timeout=30, images=None,
                  deadline=None, reasoning_effort=None, fallback=None):
    """调用大模型生成答案。

    images 是图片的 data URL 列表（可为空）：带了图片就是多模态请求，
    如果模型不接受图片，会自动退回纯文字再问一次。
    deadline 是这道题的作答截止时间戳：到点后不再发起（或重试）请求，
    已经发出的请求也会按剩余时间设置超时，避免答题时间结束后继续烧 token。
    reasoning_effort 是推理强度（DeepSeek 支持 low / high / max），按服务商
    分别传入；不传就不带这个参数。
    fallback 是可选的备用服务商 {api_key, base_url, model, reasoning_effort}：
    主服务商额度用尽、鉴权失败、限流或服务端故障时自动切换一次。
    返回 (answers, note)：
      answers 为 None 表示这次没做出答案，note 是给日志用的原因 / 说明。
    """
    if not api_key:
        return None, "没有配置 AI 作答的 API Key"
    if not model:
        return None, "没有配置 AI 作答的模型名"

    providers = [(api_key, base_url, model, reasoning_effort, "")]
    fallback = fallback if isinstance(fallback, dict) else {}
    fb_key = str(fallback.get("api_key") or "").strip()
    fb_model = str(fallback.get("model") or "").strip()
    if fb_key and fb_model and fb_key != api_key:
        providers.append((fb_key, fallback.get("base_url") or "",
                          fb_model, fallback.get("reasoning_effort"), model))

    last_note = ""
    for index, (key, url_base, mdl, effort, origin) in enumerate(providers):
        answers, note, provider_error = _solve_with_provider(
            problem, key, url_base, mdl, timeout, images, deadline, effort)
        if answers is not None:
            if origin:
                note = f"{note}，{origin} 不可用已切换"
            return answers, note
        last_note = note
        if not provider_error or index == len(providers) - 1:
            return None, note
        print(f"[AI] {note}；改用备用模型 {providers[index + 1][2]} 重试")
    return None, last_note or "AI 作答失败"
