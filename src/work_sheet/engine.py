import logging
import re
import shutil
from datetime import date, datetime, timedelta

from work_sheet.config import Config
from work_sheet.dispatch import dispatch_relay, dispatch_thread
from work_sheet.feeds import import_feeds
from work_sheet.generated import append_log, regenerate
from work_sheet.gitops import commit, dirty, file_created_date, push, sync
from work_sheet.tasks import run_task
from work_sheet.vault import (add_log, block_status, list_tasks, now, read_task, set_block_status, split_thread,
                              thread_path, thread_stem, update_block, write_task)

log = logging.getLogger(__name__)

STALE_RUNNING = "运行中断，或状态被手动改成了 running；把卡片拖回 ready 可重跑"
ASK_NOT_RUNNABLE = "提问类任务不能运行，请在线程页里回答"
LOST_ENGINE = "引擎 {engine} 失联或超时未完成。确认它不再运行这个任务后，把卡片拖回 ready 可重跑。"
MAX_PASSES = 10
DATE_PREFIX = re.compile(r"^\d{4}-\d{2}-\d{2}(?!\d)")


def pending_threads(cfg: Config) -> list[str]:
    return [p.relative_to(cfg.clone).as_posix() for p in sorted((cfg.clone / "inbox").glob("*.md"))
            if split_thread(p.read_text())[1].strip()]


def scaffold(cfg: Config) -> None:
    """Add missing vault-template files (never overwriting) and refresh the generated indexes."""
    if cfg.template_dir.is_dir():
        for src in sorted(cfg.template_dir.rglob("*")):
            dest = cfg.clone / src.relative_to(cfg.template_dir)
            if src.is_file() and not dest.exists():
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest)
    regenerate(cfg.clone)
    if dirty(cfg):
        log.info("scaffolded vault files")
        commit(cfg, "scaffold: vault files", "engine")
        push(cfg)


def feeds(cfg: Config) -> None:
    if count := import_feeds(cfg):
        log.info("imported %d briefings", count)
        commit(cfg, f"feed: {count} 篇简报", "engine")
        push(cfg)


def post_process(cfg: Config) -> None:
    """Coordinator: log the tasks other engines finished (`logged: false`) and refresh the generated files."""
    root = cfg.clone
    ids = []
    for meta in list_tasks(root):
        if meta.get("status") == "done" and meta.get("logged") is False:
            meta, body = read_task(root, meta["id"])
            append_log(root, meta.get("skill") or "", meta["title"], meta.get("files_created") or [],
                       meta.get("files_modified") or [], meta.get("files_deleted") or [])
            meta["logged"] = True
            write_task(root, meta, body)
            ids.append(meta["id"])
    if ids:
        regenerate(root)
        log.info("post-processed tasks: %s", ", ".join(ids))
        commit(cfg, f"post: {', '.join(ids)}", "engine", ids)
        push(cfg)


def overdue(cfg: Config, meta: dict) -> bool:
    """Whether another engine's running task has been claimed for more than twice its role's timeout."""
    try:
        claimed = datetime.fromisoformat(str(meta.get("claimed_at")))
    except ValueError:
        return False
    limit = timedelta(minutes=2 * cfg.roles[meta["role"]].timeout_minutes)
    return claimed.tzinfo is not None and datetime.now().astimezone() - claimed > limit


def reconcile(cfg: Config) -> None:
    """Bring task notes and their thread blocks back in line before this tick acts on them.
    A worker only fails its own interrupted tasks; the rest is the coordinator's."""
    root = cfg.clone
    changed = []
    for meta in list_tasks(root):
        meta, body = read_task(root, meta["id"])
        page = root / thread_path(meta)
        status = meta.get("status")
        if status == "running" and cfg.owns(meta):
            # The engine is serial, so its own task still running at tick start was interrupted.
            meta["status"] = "failed"
            write_task(root, meta, add_log(body, f"失败：{STALE_RUNNING}"))
            update_block(root, meta, STALE_RUNNING)
        elif not cfg.is_coordinator:
            continue
        elif status == "running":
            if not overdue(cfg, meta):
                continue
            lost = LOST_ENGINE.format(engine=meta.get("engine"))
            meta["status"] = "blocked"
            write_task(root, meta, add_log(body, f"阻塞：{lost}"))
            update_block(root, meta, lost)
        elif meta["role"] == "dispatcher" and status == "ready":
            meta["status"] = "blocked"
            write_task(root, meta, add_log(body, ASK_NOT_RUNNABLE))
            if page.exists():
                page.write_text(set_block_status(page.read_text(), meta["id"], meta["role"], "blocked"))
        else:
            shown = block_status(page.read_text(), meta["id"]) if page.exists() else None
            if shown is None or shown == status:
                continue
            write_task(root, meta, add_log(body, f"状态被手动改为 {status}"))
            page.write_text(set_block_status(page.read_text(), meta["id"], meta["role"], status))
        changed.append(meta["id"])
    if changed:
        log.info("reconciled task statuses: %s", ", ".join(changed))
        commit(cfg, "reconcile: task statuses", "engine", changed)
        push(cfg)


def inbox_date(cfg: Config, rel: str, tasks: list[dict]) -> date:
    """Creation date of an inbox page: its git add date, else earliest task date, else today."""
    if created := file_created_date(cfg, rel):
        return created
    dates = []
    for meta in tasks:
        try:
            dates.append(date.fromisoformat(str(meta.get("created") or "")[:10]))
        except ValueError:
            pass
    return min(dates) if dates else now().date()


def rename_inbox(cfg: Config) -> bool:
    """Coordinator: prefix undated inbox thread pages with their creation date (`YYYY-MM-DD <name>.md`)
    and keep task links in sync. Returns False when a push conflict dropped the renames."""
    root = cfg.clone
    inbox = root / "inbox"
    if not inbox.is_dir():
        return True
    all_tasks = list_tasks(root)
    renamed, updated_tasks = [], []
    for path in sorted(inbox.glob("*.md")):
        if DATE_PREFIX.match(path.stem) or not path.read_text().strip():
            continue
        old_stem = path.stem
        old_rel = f"inbox/{old_stem}.md"
        linked = [m for m in all_tasks if thread_stem(m) == old_stem]
        capturing = [m for m in all_tasks if old_rel in (m.get("capture") or [])]
        if any(m.get("status") == "running" for m in linked + capturing):
            # Another engine may be running this task and will write to the old thread path on finish.
            continue
        prefix = f"{inbox_date(cfg, old_rel, linked):%Y-%m-%d}"
        base = f"{prefix} {old_stem.lstrip() or 'untitled'}"
        new_stem, n = base, 1
        while (inbox / f"{new_stem}.md").exists():
            n += 1
            new_stem = f"{base}-{n}"
        path.rename(inbox / f"{new_stem}.md")
        new_rel = f"inbox/{new_stem}.md"
        seen = set()
        for meta in linked + capturing:
            tid = meta["id"]
            if tid in seen:
                continue
            seen.add(tid)
            tmeta, tbody = read_task(root, tid)
            if thread_stem(tmeta) == old_stem:
                tmeta["thread"] = f"[[{new_stem}]]"
            if tmeta.get("capture"):
                tmeta["capture"] = [new_rel if c == old_rel else c for c in tmeta["capture"]]
            write_task(root, tmeta, tbody)
            updated_tasks.append(tid)
        renamed.append(f"{old_stem} -> {new_stem}")
    if renamed:
        log.info("renamed inbox pages: %s", ", ".join(renamed))
        subject = f"inbox: rename {renamed[0]}" if len(renamed) == 1 else f"inbox: rename {len(renamed)} pages"
        commit(cfg, subject, "engine", list(dict.fromkeys(updated_tasks)))
        if not push(cfg):
            log.warning("inbox rename dropped by a conflict; will retry next tick")
            return False
    return True


def own_ready(cfg: Config) -> list[str]:
    return [m["id"] for m in list_tasks(cfg.clone) if m.get("status") == "ready" and cfg.owns(m)]  # sorted by id


def tick(cfg: Config) -> None:
    if not sync(cfg):
        log.info("origin/%s has no commits yet; nothing to do", cfg.branch)
        return
    if not cfg.is_coordinator:
        # A worker only imports its feeds and runs the tasks routed to it; all global work is the coordinator's.
        feeds(cfg)
        reconcile(cfg)
        for task_id in own_ready(cfg):
            run_task(cfg, task_id)
        return
    scaffold(cfg)
    feeds(cfg)
    post_process(cfg)
    reconcile(cfg)
    if not rename_inbox(cfg):
        return
    for path in pending_threads(cfg):
        dispatch_thread(cfg, path)
    # Relays can register new ready tasks and finished tasks can request relays, so repeat until quiet.
    unavailable = set()  # relays whose dispatcher call failed; retried next tick, not in every pass
    for _ in range(MAX_PASSES):
        relays = [m["id"] for m in list_tasks(cfg.clone) if m.get("relay") == "pending" and m["id"] not in unavailable]
        for task_id in relays:
            if not dispatch_relay(cfg, task_id):
                unavailable.add(task_id)
        ready = own_ready(cfg)
        for task_id in ready:
            run_task(cfg, task_id)
        if not relays and not ready:
            break
