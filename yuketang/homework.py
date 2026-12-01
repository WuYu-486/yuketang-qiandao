# -*- coding: utf-8 -*-
"""雨课堂作业（课件 / 试卷 / 考试）的发现、记录与提醒调度。

数据来自网页端 v2 接口：
  GET /v2/api/web/courses/list?identity=2          课程列表
  GET /v2/api/web/logs/learn/{cid}?page=0&offset=200&sort=0&actype=-1
                                                   每门课的学习日志

学习日志里与作业相关的活动类型：
  2  课件（预习xx）：截止时间在 end，完成看 view.done（或 view.depth >= count）
  4  试卷（课后作业x）：截止时间在 deadline，status 0=未作答 1=作答中 2=已提交待批改 3=已批改
  5  考试：字段与 4 相同
  20 试卷（新版），字段与 4 相同；没有 deadline 就跳过
其余类型（14 课堂课件等）没有截止时间，不参与提醒。

本模块只做纯逻辑 + 一个抓取函数，不负责发邮件：
  - 监听进程（run.py）调用 fetch_tasks + merge_tasks 发现并记录作业
  - 服务器定时任务读取同一份状态文件，到点核对后自己调用邮件工具
"""
import json
import os
import time
from contextlib import contextmanager

try:
    import fcntl
except ImportError:  # Windows 本地调试没有 fcntl
    fcntl = None

BASE = "https://www.yuketang.cn"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/118.0.0.0 Safari/537.36")
REQUEST_TIMEOUT = 20
PAGE_SIZE = 200
MAX_PAGES = 10

TASK_TYPES = {2: "courseware", 4: "paper", 5: "exam", 20: "paper"}
KIND_NAMES = {"courseware": "课件", "paper": "试卷", "exam": "考试"}
STATUS_NAMES = {0: "未作答", 1: "作答中", 2: "已提交待批改", 3: "已批改", -1: "未作答"}

HOUR_MS = 3600 * 1000
URGENT_WINDOW_MS = 4 * HOUR_MS
NEAR_WINDOW_MS = 24 * HOUR_MS
FAR_WINDOW_MS = 48 * HOUR_MS
URGENT_COOLDOWN_MS = 55 * 60 * 1000
STAGE_NAMES = {"urgent": "紧急", "24h": "24小时", "48h": "48小时"}
STAGE_RANK = {"urgent": 0, "24h": 1, "48h": 2}

PRUNE_AFTER_MS = 14 * 24 * HOUR_MS


# ---------------------------------------------------------------- 状态文件

def now_ms():
    return int(time.time() * 1000)


def default_state_path(name):
    """状态文件位置：服务器用 YKT_STATE 目录，本地放当前目录。"""
    state_dir = os.environ.get("YKT_STATE")
    if state_dir:
        return os.path.join(state_dir, f"homework_{name}.json")
    return os.path.join(os.getcwd(), f"homework_state_{name}.json")


def load_state(path, account=""):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict) or not isinstance(state.get("tasks"), dict):
            raise ValueError("状态文件格式不对")
        return state
    except (OSError, ValueError):
        return {"version": 1, "account": account, "updated_at": 0, "tasks": {}}


def save_state(path, state):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


@contextmanager
def locked_state(path, account="", save=True):
    """独占状态文件：监听进程的发现线程和定时提醒任务可能同时写，必须加锁。

    save=False 用于演练：只读加锁，退出时不回写。
    """
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    lock_file = open(path + ".lock", "a+")
    try:
        if fcntl is not None:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
        state = load_state(path, account)
        if account:
            state["account"] = account
        yield state
        if save:
            save_state(path, state)
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
            except OSError:
                pass
        lock_file.close()


# ---------------------------------------------------------------- 抓取与解析

def _headers(cookie):
    return {
        "referer": BASE + "/v2/web/index",
        "User-Agent": UA,
        "cookie": cookie or "",
        "xtbz": "cloud",
    }


def _get_json(session, path, cookie, timeout):
    url = path if path.startswith("http") else BASE + path
    res = session.get(url, headers=_headers(cookie), timeout=timeout)
    try:
        data = res.json()
    except ValueError as e:
        raise RuntimeError(f"雨课堂返回非 JSON（HTTP {res.status_code}）") from e
    if isinstance(data, dict):
        for field in ("errcode", "error_code", "code"):
            code = data.get(field)
            if code not in (None, 0, "0", "Success", "success"):
                raise RuntimeError(f"雨课堂接口失败（{field}={code}）")
    return data


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def activity_completed(activity, kind):
    """判断活动是否已完成（用于“提醒前检查是否已完成”）。"""
    if kind == "courseware":
        view = activity.get("view") or {}
        if view.get("done") is True:
            return True
        depth = _as_int(view.get("depth"))
        count = _as_int(activity.get("count"))
        return count > 0 and depth >= count
    # 试卷 / 考试：2=已提交待批改，3=已批改，均视为已完成；0/1 未完成
    return _as_int(activity.get("status")) >= 2


def activity_status_text(activity, kind):
    if kind == "courseware":
        view = activity.get("view") or {}
        depth = _as_int(view.get("depth"))
        count = _as_int(activity.get("count"))
        if activity_completed(activity, kind):
            return "已完成"
        return f"学习进度 {depth}/{count}" if count else "未完成"
    status = _as_int(activity.get("status"))
    return STATUS_NAMES.get(status, f"状态 {status}")


def parse_activity(course_name, classroom_id, activity):
    """把一个学习日志活动转成作业任务；不相关或没有截止时间返回 None。"""
    if not isinstance(activity, dict):
        return None
    activity_type = _as_int(activity.get("type"))
    kind = TASK_TYPES.get(activity_type)
    if not kind:
        return None
    deadline = _as_int(activity.get("end") if activity_type == 2 else activity.get("deadline"))
    if deadline <= 0:
        return None
    activity_id = activity.get("id") or activity.get("courseware_id")
    if not activity_id:
        return None
    title = str(activity.get("title") or KIND_NAMES[kind]).strip()
    return {
        "key": f"{classroom_id}:{activity_type}:{activity_id}",
        "classroom_id": classroom_id,
        "activity_id": str(activity_id),
        "activity_type": activity_type,
        "kind": kind,
        "course": course_name or "未命名课程",
        "title": title,
        "start": _as_int(activity.get("create_time")),
        "deadline": deadline,
        "completed": activity_completed(activity, kind),
        "status_text": activity_status_text(activity, kind),
        "link": f"{BASE}/v2/web/studentLog/{classroom_id}",
    }


def fetch_tasks(cookie, timeout=REQUEST_TIMEOUT, session=None):
    """抓取所有课程的学习日志，返回作业任务列表（不含状态合并）。"""
    import requests

    session = session or requests.Session()
    courses = _get_json(session, "/v2/api/web/courses/list?identity=2", cookie, timeout)
    course_list = ((courses.get("data") or {}).get("list")) or []
    tasks = []
    for course in course_list:
        if not isinstance(course, dict):
            continue
        cid = course.get("classroom_id")
        if not cid:
            continue
        name = str(course.get("name") or (course.get("course") or {}).get("name") or "").strip()
        for page in range(MAX_PAGES):
            data = _get_json(
                session,
                f"/v2/api/web/logs/learn/{cid}?page={page}&offset={PAGE_SIZE}&sort=0&actype=-1",
                cookie, timeout)
            activities = ((data.get("data") or {}).get("activities")) or []
            for activity in activities:
                task = parse_activity(name, cid, activity)
                if task:
                    tasks.append(task)
            if len(activities) < PAGE_SIZE:
                break
    return tasks


# ---------------------------------------------------------------- 合并与状态

def merge_tasks(state, tasks, now_ms_value=None):
    """把本次抓取结果并入状态文件。

    返回 {"new": [...], "changed": [...]}，changed 表示截止时间发生变动。
    """
    now = now_ms_value if now_ms_value is not None else now_ms()
    stored = state.setdefault("tasks", {})
    seen = set()
    info = {"new": [], "changed": []}
    for task in tasks:
        key = task["key"]
        seen.add(key)
        deadline = _as_int(task.get("deadline"))
        # 截止时间早已过去的作业不再入库：否则每次抓取都会先被当成
        # “新作业”记一遍，又被下面的清理删掉，日志里反复刷屏。
        if deadline and deadline < now - PRUNE_AFTER_MS:
            stored.pop(key, None)
            continue
        expired = bool(deadline) and deadline <= now
        old = stored.get(key)
        if old is None:
            record = dict(task)
            record.update({
                "reminded": {"h48": expired, "h24": expired},
                "last_urgent_at": now if expired else 0,
                "first_seen": now,
                "last_seen": now,
            })
            stored[key] = record
            # 已经过期的作业没有提醒价值，安静记录，不算“新作业”
            if not expired:
                info["new"].append(record)
            continue
        if _as_int(old.get("deadline")) != deadline:
            if not expired:
                info["changed"].append({
                    "key": key,
                    "course": task["course"],
                    "title": task["title"],
                    "old": _as_int(old.get("deadline")),
                    "new": deadline,
                })
            # 截止时间变了，按新时间重新排提醒
            old["reminded"] = {"h48": False, "h24": False}
            old["last_urgent_at"] = 0
        old.update({
            "course": task["course"],
            "title": task["title"],
            "kind": task["kind"],
            "activity_type": task["activity_type"],
            "classroom_id": task["classroom_id"],
            "activity_id": task["activity_id"],
            "deadline": task["deadline"],
            "completed": task["completed"],
            "status_text": task["status_text"],
            "link": task["link"],
            "last_seen": now,
        })
        if _as_int(task.get("start")) > 0:
            old["start"] = task["start"]
    # 清理过期很久的旧作业，避免状态文件无限增长
    for key in list(stored):
        record = stored[key]
        if _as_int(record.get("deadline")) and _as_int(record["deadline"]) < now - PRUNE_AFTER_MS:
            del stored[key]
        elif _as_int(record.get("last_seen")) < now - PRUNE_AFTER_MS * 2:
            del stored[key]
    state["updated_at"] = now
    return info


# ---------------------------------------------------------------- 提醒调度

def due_stage(task, now):
    """当前该发哪个阶段的提醒；不该发返回 None。

    优先级：紧急 > 24小时 > 48小时。错过的时间点（监听关闭时）在下次检查时补发，
    但一次只发该任务最紧急的那个阶段，避免补课式连发。
    """
    deadline = _as_int(task.get("deadline"))
    if not deadline or deadline <= now:
        return None
    if task.get("completed"):
        return None
    reminded = task.get("reminded") or {}
    remaining = deadline - now
    if remaining <= URGENT_WINDOW_MS:
        last = _as_int(task.get("last_urgent_at"))
        if last <= 0 or now - last >= URGENT_COOLDOWN_MS:
            return "urgent"
        return None
    if remaining <= NEAR_WINDOW_MS and not reminded.get("h24"):
        return "24h"
    if remaining <= FAR_WINDOW_MS and not reminded.get("h48"):
        return "48h"
    return None


def mark_reminded(task, stage, now):
    reminded = task.setdefault("reminded", {"h48": False, "h24": False})
    if stage == "urgent":
        task["last_urgent_at"] = now
        reminded["h48"] = True
        reminded["h24"] = True
    elif stage == "24h":
        reminded["h24"] = True
        reminded["h48"] = True
    elif stage == "48h":
        reminded["h48"] = True


def reminder_items(state, now):
    """返回 [(key, task, stage), ...]，按截止时间从近到远排序。"""
    items = []
    for key, task in (state.get("tasks") or {}).items():
        stage = due_stage(task, now)
        if stage:
            items.append((key, task, stage))
    items.sort(key=lambda item: (_as_int(item[1].get("deadline")), STAGE_RANK.get(item[2], 9)))
    return items


# ---------------------------------------------------------------- 邮件格式

def fmt_time(ms):
    if not ms:
        return "未知"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ms / 1000))


def fmt_remaining(ms):
    minutes = max(0, int(ms // 60000))
    days, rest = divmod(minutes, 1440)
    hours, minutes = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days} 天")
    if hours or days:
        parts.append(f"{hours} 小时")
    parts.append(f"{minutes} 分")
    return " ".join(parts)


def format_email(account, items, now):
    """生成 (主题, 正文)。items 为 reminder_items 的返回值。"""
    counts = {}
    for _, _, stage in items:
        counts[stage] = counts.get(stage, 0) + 1
    tags = []
    for stage in ("urgent", "24h", "48h"):
        if counts.get(stage):
            tags.append(f"{STAGE_NAMES[stage]} {counts[stage]}")
    subject = "【雨课堂作业提醒】" + (" · ".join(tags) if tags else f"{len(items)} 个待完成")

    lines = [
        f"雨课堂作业提醒 · 账号 {account or '未命名'}",
        f"检查时间：{fmt_time(now)}",
        "",
    ]
    for _, task, stage in items:
        lines.append(f"[{STAGE_NAMES[stage]}] 剩余 {fmt_remaining(_as_int(task['deadline']) - now)}")
        lines.append(f"  课程：{task.get('course') or '未命名课程'}")
        lines.append(f"  类型：{KIND_NAMES.get(task.get('kind'), '作业')}")
        lines.append(f"  标题：{task.get('title') or '未命名'}")
        lines.append(f"  时间：{fmt_time(_as_int(task.get('start')))} ~ {fmt_time(_as_int(task.get('deadline')))}")
        lines.append(f"  状态：{task.get('status_text') or '未完成'}")
        lines.append(f"  链接：{task.get('link') or ''}")
        lines.append("")
    return subject, "\n".join(lines).rstrip() + "\n"


def log_line(text):
    print(f"[作业] {time.strftime('%Y-%m-%d %H:%M:%S')} {text}", flush=True)
