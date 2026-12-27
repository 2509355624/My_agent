"""3060 远程算力分流判定（纯函数，不碰网络、不 import jobs）。"""

import json

I2I_PLACEHOLDERS = ("__I2I_SRC__", "__SOURCE_IMAGE__")


def is_eligible_task(skill: str, allowed_skills, workflow=None,
                     i2i_src=None, nai_i2i=None, priority: bool = False) -> bool:
    """渠道在白名单、非图生图、非独占批量才可下放 3060。"""
    if not skill or skill not in tuple(allowed_skills or ()):
        return False
    if i2i_src or nai_i2i or priority:
        return False
    if workflow is not None:
        blob = json.dumps(workflow, ensure_ascii=False)
        if any(ph in blob for ph in I2I_PLACEHOLDERS):
            return False
    return True


def should_route_remote(*, skill: str, enabled: bool, token: str,
                        allowed_skills, local_busy: bool,
                        remote_ready: bool, remote_can_accept: bool,
                        remote_depth: int, remote_max_queue: int,
                        workflow=None, i2i_src=None, nai_i2i=None,
                        priority: bool = False) -> bool:
    """默认策略：5070 本地忙、3060 在线且有余量时才把新任务派给 3060。

    两台都闲时保留给 5070（5070 出图更快且无网络往返）；3060 满负荷或离线
    一律留在 5070 本地排，不让用户替机器状态买单。
    """
    if not enabled or not token or not local_busy:
        return False
    if not remote_ready or not remote_can_accept:
        return False
    if remote_depth >= remote_max_queue:
        return False
    return is_eligible_task(skill, allowed_skills, workflow,
                            i2i_src, nai_i2i, priority)


def run_timeout_seconds(task_timeout_s: float, min_run_timeout_s: float) -> float:
    """开跑后的远程执行超时：渠道超时与 3060 实测下限取大者。"""
    return max(float(task_timeout_s or 0), float(min_run_timeout_s or 0))
