from datetime import datetime, timedelta

from conftest import Env, git, register
from test_deploy import restore_tz  # noqa: F401
from test_engine import article, last_block
from test_engines import Engines, engines  # noqa: F401
from test_m1 import subjects_since, task_meta

from work_sheet.vault import thread_path, thread_stem


def test_thread_stem_and_path_handle_obsidian_absolute_links():
    assert thread_stem({"thread": "[[2026-11-27 主题]]"}) == "2026-11-27 主题"
    assert thread_stem({"thread": "[[inbox/2026-11-27 主题]]"}) == "2026-11-27 主题"
    assert thread_stem({"thread": "[[inbox/2026-11-27 主题.md|别名]]"}) == "2026-11-27 主题"
    assert thread_path({"thread": "[[inbox/2026-11-27 主题]]"}) == "inbox/2026-11-27 主题.md"
    assert thread_path({"thread": "[[2026-11-27 主题]]"}) == "inbox/2026-11-27 主题.md"


def test_undated_inbox_is_renamed_by_creation_date_before_dispatch(seeded: Env):
    env = seeded
    src = article(env)
    env.push({"inbox/新任务.md": f"收录 {src}\n"}, author_date="2026-05-10T12:00:00+09:00")
    head = env.remote_head()
    env.respond(register(capture=[str(src)]))
    env.tick()
    env.pull()

    [task] = env.new_tasks()
    tid = task["id"]
    assert not (env.human / "inbox/新任务.md").exists()
    assert (env.human / "inbox/2026-05-10 新任务.md").exists()
    assert task["thread"] == "[[2026-05-10 新任务]]" and task["status"] == "done"
    assert last_block(env.text("inbox/2026-05-10 新任务.md"))[0] == f"> [!task] [[{tid}]] · librarian · done"
    assert subjects_since(env, head) == [
        "inbox: rename 新任务 -> 2026-05-10 新任务",
        "dispatch: 2026-05-10 新任务",
        f"task({tid}): running",
        f"task({tid}): 收录样例文章",
    ]
    prompt = (env.state / "vault" / "runs" / "dispatch-1" / "prompt.md").read_text()
    assert "Path: inbox/2026-05-10 新任务.md\n" in prompt

    # Next tick is a no-op: already date-prefixed.
    head = env.remote_head()
    env.tick()
    assert env.remote_head() == head


def test_inbox_creation_date_respects_worksheet_timezone(seeded: Env, monkeypatch, restore_tz):  # noqa: F811
    env = seeded
    monkeypatch.setenv("WORKSHEET_TIMEZONE", "Asia/Tokyo")
    # 2026-05-10 20:00 UTC is 2026-05-11 05:00 in Asia/Tokyo.
    env.push({"inbox/夜里提交.md": "今天天气不错\n"}, author_date="2026-05-10T20:00:00+00:00")
    env.respond({"action": "ignore", "reason": "无关"})
    env.tick()
    env.pull()
    assert not (env.human / "inbox/夜里提交.md").exists()
    assert (env.human / "inbox/2026-05-11 夜里提交.md").exists()


def test_inbox_rename_handles_collisions_and_skips_dated_empty_attachments(seeded: Env):
    env = seeded
    env.push({
        "inbox/2026-05-10 已带日期.md": "内容\n\n> [!note] dispatcher · 未登记任务\n> 无关\n",
        "inbox/2026-05-10-横线.md": "内容\n\n> [!note] dispatcher · 未登记任务\n> 无关\n",
        "inbox/2026-05-10 重复.md": "已有\n\n> [!note] dispatcher · 未登记任务\n> 无关\n",
        "inbox/重复.md": "新的重复\n",
        "inbox/空白.md": "   \n\n",
        "inbox/attachments/notes.md": "附件\n",
    }, author_date="2026-05-10T10:00:00+09:00")
    env.respond({"action": "ignore", "reason": "无关"})
    env.tick()
    env.pull()

    assert (env.human / "inbox/2026-05-10 已带日期.md").exists()
    assert (env.human / "inbox/2026-05-10-横线.md").exists()
    assert env.text("inbox/2026-05-10 重复.md").startswith("已有")
    assert not (env.human / "inbox/重复.md").exists()
    assert env.text("inbox/2026-05-10 重复-2.md").startswith("新的重复")
    assert (env.human / "inbox/空白.md").exists()
    assert (env.human / "inbox/attachments/notes.md").exists()


def test_inbox_rename_updates_existing_tasks_and_capture_paths(seeded: Env):
    env = seeded
    env.push({
        "inbox/旧线程.md": "收录本文\n\n> [!task] [[T-20260508-001]] · librarian · blocked\n> 阻塞\n",
        "tasks/T-20260508-001.md": (
            '---\nid: T-20260508-001\ntitle: 收录旧线程\nstatus: blocked\nrole: librarian\nskill: ingest\n'
            'thread: "[[inbox/旧线程]]"\ncreated: 2026-05-08T10:00\ncapture:\n- inbox/旧线程.md\n'
            'context: []\noutputs: []\n---\n## 简报\n收录\n\n## 记录\n'
        ),
    }, author_date="2026-05-08T10:00:00+09:00")
    head = env.remote_head()
    env.tick()
    env.pull()

    assert subjects_since(env, head) == ["inbox: rename 旧线程 -> 2026-05-08 旧线程"]
    assert git(env.remote, "log", "-1", "--format=%(trailers:key=Task,valueonly,separator=%x2C)|"
               "%(trailers:key=Role,valueonly,separator=,)").strip() == "T-20260508-001|engine"
    assert not (env.human / "inbox/旧线程.md").exists()
    assert (env.human / "inbox/2026-05-08 旧线程.md").exists()
    meta = task_meta(env, "T-20260508-001")
    assert meta["thread"] == "[[2026-05-08 旧线程]]"
    assert meta["capture"] == ["inbox/2026-05-08 旧线程.md"]


def test_worker_does_not_rename_and_running_thread_is_skipped(engines: Engines):  # noqa: F811
    env = engines.env
    env.push({"inbox/新消息.md": "随便聊聊\n"}, author_date="2026-05-09T12:00:00+09:00")
    head = env.remote_head()
    engines.tick("mac")  # worker must not rename inbox pages
    assert env.remote_head() == head

    claimed = (datetime.now().astimezone() - timedelta(seconds=10)).isoformat(timespec="seconds")
    env.push({
        "inbox/运行中.md": "做事\n\n> [!task] [[T-20260509-001]] · librarian · running\n> t\n",
        "tasks/T-20260509-001.md": (
            f'---\nid: T-20260509-001\ntitle: t\nstatus: running\nrole: librarian\nskill: ingest\nengine: mac\n'
            f'thread: "[[运行中]]"\nclaimed_at: "{claimed}"\n---\n## 简报\nx\n\n## 记录\n'
        ),
        "inbox/另一条.md": "测试\n",
    }, author_date="2026-05-09T12:05:00+09:00")
    env.respond({"action": "ignore", "reason": "无关"}, {"action": "ignore", "reason": "无关"})
    engines.tick("oracle")
    env.pull()

    assert (env.human / "inbox/运行中.md").exists()  # skipped while its task is running
    assert (env.human / "inbox/2026-05-09 新消息.md").exists()
    assert (env.human / "inbox/2026-05-09 另一条.md").exists()


def test_obsidian_absolute_thread_links_work_in_followup_and_reconcile(seeded: Env):
    env = seeded
    src = article(env)
    env.push({
        "inbox/2026-05-01 已改名.md": "最初要求\n\n> [!task] [[T-20260501-001]] · librarian · blocked\n> 缺文件\n",
        "tasks/T-20260501-001.md": (
            '---\nid: T-20260501-001\ntitle: 收录\nstatus: blocked\nrole: librarian\nskill: ingest\n'
            'thread: "[[inbox/2026-05-01 已改名]]"\ncreated: 2026-05-01T10:00\ncontext: []\noutputs: []\n'
            '---\n## 简报\n收录\n\n## 记录\n'
        ),
    })

    # Follow-up sees the existing task and closes the blocked parent in the thread page.
    env.push({"inbox/2026-05-01 已改名.md": env.text("inbox/2026-05-01 已改名.md") + f"\n补上文件 {src}\n"})
    retry = register(capture=[str(src)])
    retry["tasks"][0]["parent"] = "T-20260501-001"
    env.respond(retry)
    env.tick()
    env.pull()

    prompt = (env.state / "vault" / "runs" / "dispatch-1" / "prompt.md").read_text()
    assert "- T-20260501-001 · ingest（librarian） · blocked · 收录" in prompt
    assert task_meta(env, "T-20260501-001")["status"] == "done"
    assert "> [!task] [[T-20260501-001]] · librarian · done" in env.text("inbox/2026-05-01 已改名.md")

    # Manual status change in task note reconciles cleanly with [[inbox/...]] thread link.
    note_path = "tasks/T-20260501-001.md"
    env.push({note_path: env.text(note_path).replace("status: done", "status: cancelled", 1)})
    env.tick()
    env.pull()
    assert "> [!task] [[T-20260501-001]] · librarian · cancelled" in env.text("inbox/2026-05-01 已改名.md")
