"""荔枝双臂规则：左臂采摘，右臂扶枝；每次左夹爪合拢算一次抓取尝试，最后一次算抓到，之前的算空抓。

左臂：空闲 → 接近 → 抓取 → 观察 → 放置 → 复位。空抓（需要在核对图上确认夹爪里没有果柄）：
  - 在树前就地张开：合拢那段排除；往回撤看夹爪记为观察，重新张开接近记为调整恢复，都算下一次尝试；
  - 空夹爪被带到最终放置姿态附近才张开：从合拢到张开整段排除。
右臂：空闲 → 接近 → 扶枝 → 复位。没有合拢的录像整条标为待确认。

平台从 stdin 传入 JSON（state、fps、cameras、subtasks、params），本脚本向 stdout 输出草稿 JSON。
params（都可省略）：left_gripper=7, right_gripper=15, left_joints=[0, 7], right_joints=[8, 15],
closed_below=0.5, moving_speed=0.08, release_joint_tol=0.25（弧度，空抓张开处与最终放置姿态的关节距离），
evidence_camera="observation.images.cam_left_wrist"。
"""

import json
import sys

import numpy as np


def speed(joints, fps):
    v = np.r_[0, np.linalg.norm(np.diff(joints, axis=0), axis=1)] * fps
    return np.convolve(v, np.ones(9) / 9, "same")


def closures(g, thr):
    closed = g < thr
    out, start = [], 0 if closed[0] else None
    for e in (np.flatnonzero(np.diff(closed.astype(int))) + 1).tolist():
        if closed[e]:
            start = e
        else:
            out.append((start, e - 1))
            start = None
    if start is not None:
        out.append((start, len(g) - 1))
    return out


def close_begin(g, cross):
    """First frame of the closing motion that ends in `cross`."""
    f = cross
    while f > 0 and g[f - 1] - g[f] > -1e-4 and g[f - 1] > g[f] - 1e-4 and g[f - 1] < g[0] + 0.5:
        if g[f - 1] >= g[:max(1, cross - 30)].max() - 0.02:
            break
        f -= 1
    return f


def open_end(g, last_closed):
    """First frame after the opening motion settles."""
    f = last_closed + 1
    while f + 1 < len(g) and g[f + 1] - g[f] > 0.005:
        f += 1
    return min(len(g) - 1, f)


def settle_closed(g, cross):
    f = cross
    while f + 1 < len(g) and g[f] - g[f + 1] > 0.002:
        f += 1
    return f


def moving(v, thr, gap=15):
    act = np.flatnonzero(v > thr)
    if not len(act):
        return []
    out, a, b = [], act[0], act[0]
    for f in act[1:]:
        if f - b > gap:
            out.append((int(a), int(b)))
            a = f
        b = f
    out.append((int(a), int(b)))
    return out


def seg(arm, k, a, b, attempt=1, outcome="success", usage="keep", why=""):
    return {"arm": arm, "subtask_id": k, "start": int(a), "end": int(b), "attempt": attempt, "outcome": outcome,
            "usage": usage, "role": "recovery" if k == "recovery" else "normal", "why": why}


def label(data):
    p = data.get("params") or {}
    s = np.asarray(data["state"], dtype=float)
    n, fps = len(s), float(data["fps"])
    lj, rj = slice(*p.get("left_joints", [0, 7])), slice(*p.get("right_joints", [8, 15]))
    gl, gr = s[:, p.get("left_gripper", 7)], s[:, p.get("right_gripper", 15)]
    thr, still = p.get("closed_below", 0.5), p.get("moving_speed", 0.08)
    vl, vr = speed(s[:, lj], fps), speed(s[:, rj], fps)
    camera = p.get("evidence_camera", "observation.images.cam_left_wrist")
    camera = camera if camera in data["cameras"] else None

    cl = []
    for a, b in closures(gl, thr):
        if b - a < round(0.2 * fps):  # shorter than 0.2 s: not a grasp
            continue
        m = a + int(np.argmin(gl[a:b + 1]))
        rise = np.flatnonzero(gl[m:b + 1] > gl[m] + 0.25)
        cl.append((a, m + int(rise[0]) - 1) if len(rise) and b - (m + rise[0]) > 9 else (a, b))
    if not cl:
        return {"outcome": "uncertain", "split": "review", "summary": "左夹爪没有合拢，整条待人工确认",
                "intervals": [{**seg("both", "other", 0, n - 1, usage="review", why="没有检测到抓取"),
                               "outcome": "uncertain", "quality": "review"}]}

    evidence = []
    for k, (a, b) in enumerate(cl, 1):
        evidence += [{"frame": int(min(settle_closed(gl, a) + 3, b)), "camera": camera, "caption": f"第{k}次 合紧后"},
                     {"frame": int(max(a, b - 2)), "camera": camera, "caption": f"第{k}次 张开前"}]
    final = len(cl) - 1
    release_pose = s[cl[final][1], lj]
    tol = p.get("release_joint_tol", 0.25)
    left_moves = moving(vl, still)
    move = left_moves[0][0] if left_moves else 0
    out = [seg("left", "idle", 0, move - 1)] if move > 0 else []
    cursor, lead, attempt = move, "approach", 1
    for k, closure in enumerate(cl):
        a = close_begin(gl, closure[0])
        out.append(seg("left", lead, cursor, a - 1, attempt, why="" if lead == "approach" else "空抓后张开并重新接近果串"))
        release = open_end(gl, closure[1])
        if k < final:
            full = a + int(np.argmin(gl[a:closure[1] + 1]))
            if np.linalg.norm(s[closure[1], lj] - release_pose) >= tol:
                out.append(seg("left", "grasp", a, full, attempt, "failure", "exclude", "在偏了的位置合拢，夹爪中无果柄（空抓）"))
                attempt += 1
                out.append(seg("left", "observe", full + 1, closure[1], attempt, why="空抓后往回撤观察：夹爪中间没有果柄"))
                cursor = closure[1] + 1
            else:
                out.append(seg("left", "grasp", a, release, attempt, "failure", "exclude",
                               "空抓后把空夹爪带到放置处才张开（不教给模型）"))
                attempt += 1
                cursor = release + 1
            lead = "recovery"
            continue
        b = min(settle_closed(gl, closure[0]) + 12, closure[1] - 1)
        lo_w, hi_w = b + int(0.2 * (closure[1] - b)), b + int(0.8 * (closure[1] - b))
        split = int(lo_w + np.argmin(vl[lo_w:hi_w])) if hi_w > lo_w + 2 else (b + closure[1]) // 2
        out += [seg("left", "grasp", a, b, attempt), seg("left", "observe", b + 1, split - 1, attempt),
                seg("left", "place", split, release, attempt)]
        cursor = release + 1
        out.append(seg("left", "reset", cursor, n - 1, attempt))

    rc, right_moves = closures(gr, thr), moving(vr, still)
    if rc and right_moves:
        start = right_moves[0][0]
        hold = max(close_begin(gr, rc[0][0]), right_moves[0][1] + 1)
        tail = [e for e in right_moves if e[0] > cursor - 30]
        reset = tail[0][0] if tail else rc[-1][1] + 1
        right = ([seg("right", "idle", 0, start - 1)] if start > 0 else []) + \
                ([seg("right", "approach", start, hold - 1)] if hold > start else []) + \
                [seg("right", "hold_branch", hold, reset - 1)] + ([seg("right", "reset", reset, n - 1)] if reset < n else [])
    else:
        right = [seg("right", "idle", 0, n - 1)]
    misses = len(cl) - 1
    summary = f"左夹爪合拢 {len(cl)} 次" + (f"：前 {misses} 次按空抓处理，最后一次按抓到处理，请在核对图上确认" if misses
                                       else "，按一次抓到处理，请在核对图上确认夹爪里有果柄")
    return {"outcome": "success", "split": "review", "summary": summary, "evidence": evidence,
            "intervals": [x for x in out + right if x["end"] >= x["start"]]}


if __name__ == "__main__":
    json.dump(label(json.load(sys.stdin)), sys.stdout, ensure_ascii=False)
