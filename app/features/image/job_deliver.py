"""出图后的投递、审核拦截汇总与静默重抽（从 jobs.process 抽出，供本地与 3060 远程共用）。

所有外部依赖经 `hooks` 参数在调用时晚绑定传入，避免反向 import jobs 造成循环依赖，
同时保留老测试对 `jobs._send_image` / `jobs._notice` 等的 mock.patch 行为。
"""

import logging
import random
import time

log = logging.getLogger("job_deliver")


def _save_anima_last_image(job, first_name: str) -> None:
    if job.skill != "_anima_random":
        return
    try:
        from app.features.image import anima_random
        anima_random.save_last_image(first_name)
    except Exception:
        log.warning("补记随心配成品图路径失败", exc_info=True)


def _send_kwargs(job, quiet_audit: bool) -> dict:
    kw = {
        "skill": job.skill or "",
        "seed": job.seed,
        "prompt": job.prompt or "",
        "reply_to": getattr(job, "reply_to", "") or "",
        "at_user": getattr(job, "at_user", None),
        "anima_draw": getattr(job, "anima_draw", None),
    }
    if quiet_audit:
        kw["notify"] = False
    return kw


def _send_batch(job, names: list, hooks) -> tuple[int, int]:
    """逐张过审发送，返回 (已发张数, 被拦张数)。"""
    silent = bool(getattr(job, "audit_silent", False))
    batch = len(names) > 1
    quiet_audit = silent or batch
    sent = 0
    for name in names:
        sent += 1 if hooks.send_image(
            job.target, job.target_id, name, job.tag, **_send_kwargs(job, quiet_audit)) else 0
    return sent, len(names) - sent


def _try_silent_resample(job, hooks) -> bool:
    """随机口令被拦 → 换提示词与种子在本 job 上静默重抽。返回 True 表示已接管。"""
    silent = bool(getattr(job, "audit_silent", False))
    if silent and getattr(job, "resample_fn", None) and job.retry_left > 0:
        job.retry_left -= 1
        new_prompt = job.resample_fn()
        if new_prompt:
            from app.tools.normal import generate_image as gi
            new_seed = random.randint(0, 2 ** 31 - 1)
            wf = gi.build_t2i_workflow(job.skill, new_prompt, new_seed)
            if wf is not None:
                log.info("随机图被审核拦下，静默重抽（剩 %d 次）%s %s",
                         job.retry_left, job.target, job.target_id)
                job.workflow = wf
                job.prompt = new_prompt
                job.seed = new_seed
                job.error = None
                job.started = time.time()
                hooks.process(job)
                return True
    return False


def _notify_zero_sent(job, names: list, blocked: int, hooks) -> None:
    """一张都没发出去时的三条分支（静默重抽 / 软话术 / 汇总拦截提示）。"""
    silent = bool(getattr(job, "audit_silent", False))
    batch = len(names) > 1
    if silent and _try_silent_resample(job, hooks):
        return
    if silent:
        hooks.notify_random_blocked(job)
        return
    log.info("生图全部被审核拦下，未发回 %s %s（%d 张）",
             job.target, job.target_id, len(names))
    if blocked and batch:
        hooks.notify_batch_blocked(job.target, job.target_id, 0, blocked, len(names))


def _record_sent(job, names: list, sent: int, blocked: int, hooks) -> None:
    log.info("生图完成已发回 %s %s：%d/%d 张（编号 %s，渠道 %s，seed %s，耗时 %.1f 秒）",
             job.target, job.target_id, sent, len(names), job.tag,
             job.skill or "默认", job.seed, hooks.elapsed(job))
    hooks.image_log.save(job.tag, prompt=job.prompt, file=names[0],
                         skill=job.skill or "", target=job.target,
                         target_id=job.target_id,
                         seed="" if job.seed is None else job.seed)
    if blocked and len(names) > 1:
        hooks.notify_batch_blocked(job.target, job.target_id,
                                   sent, blocked, len(names))


def deliver_outputs(job, entry, hooks):
    """本地与远程共用的成功出图收尾：记 entry、投递/静默重抽、审核话术与账本。

    静默重抽返回 `hooks.process(job)` 的哨兵（如移交本地重跑）时向上透传，
    其余正常路径返回 None。
    """
    names = hooks.output_images(entry, body=hooks.comfy_body(job))
    if not names:
        job.error = RuntimeError("跑完了但没找到图片")
        if not job.quiet:
            hooks.notice(job)
        return None
    if getattr(job, "stopped", False):
        from app.core.cancel import Cancelled
        job.error = Cancelled("用户终止了这个任务")
        log.info("图刚要投递时发现已被终止，丢弃（%s %s）", job.skill or "?", job.tag or "")
        return None
    job.entry = entry
    job.skill_done = True
    _save_anima_last_image(job, names[0])
    if job.target is None or job.quiet:
        return None
    try:
        sent, blocked = _send_batch(job, names, hooks)
        if sent:
            _record_sent(job, names, sent, blocked, hooks)
        else:
            _notify_zero_sent(job, names, blocked, hooks)
    except Exception as exc:
        job.error = exc
        hooks.notice(job, stage="send")
    return None
