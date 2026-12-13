#!/usr/bin/env python
"""Wi-Fi 一次连接完成：读 C9 → 确认 → 写 C9 → 读回校验。

为什么要单进程：相机在 PTP/IP 会话关闭后可能立刻退出「连接到计算机」，
电脑随之切回普通网络。分两个进程（probe 再 write）会在第二步连不上。
这里保持同一条 TCP 会话，确认提示期间也不断开。

安全约定：
  · 只碰 C9（Wi-Fi 与 USB 同一套编号：C1..C9 = 0xC9..0xD1，C9 = 0xD1）
  · 先读原内容并落盘备份，再写
  · 写前若 C9 已是 614 字节完整曲线，默认拒绝覆盖（--force 才写）
  · 写完立刻读回逐字节比对，不一致只报告，不自动补救
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import numpy as np

from z30fit import payload as pl
from z30fit import ptpip
from z30fit.identity import load_or_create

ROOT = Path(__file__).parent
OUT = ROOT / "out" / "write"
C9_SLOT = 0xD1  # Wi-Fi 与 USB 同一套编号：C1=0xC9 … C9=0xD1


def describe(data: bytes) -> str:
    if not any(data):
        return "空槽"
    if len(data) == pl.PAYLOAD_SIZE:
        info = pl.parse_payload(data)
        return f"614 字节完整配方「{info['name']}」"
    if len(data) == 36:
        name = data[2:0x16].rstrip(b"\x00").decode("ascii", "replace")
        return f"36 字节仅参数「{name}」"
    return f"{len(data)} 字节未知形态"


def scan(cam: ptpip.PtpIpCamera, start: int = 0xC9, end: int = 0xD1) -> None:
    """列出 C1–C9（0xC9–0xD1）实际存在哪些槽（只读，保持当前会话）。"""
    print("  扫描 0xC9–0xD1（C1–C9，只读）：")
    for slot in range(start, end + 1):
        try:
            data = cam.get_pict_ctrl(slot)
        except ptpip.PtpIpError as exc:
            print(f"    0x{slot:02X}: 失败（{exc}）")
            continue
        print(f"    0x{slot:02X}: {len(data):>3} 字节  {describe(data)}")


def clean_name(text: str) -> str:
    cleaned = "".join(c for c in text if 0x20 <= ord(c) < 0x7F).strip()
    return (cleaned or "TEST-ID")[:19]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Wi-Fi 一次连接：读 C9 → 写 C9 → 读回校验")
    ap.add_argument("--host", default=ptpip.DEFAULT_HOST)
    ap.add_argument("--port", type=int, default=ptpip.DEFAULT_PORT)
    ap.add_argument("--name", default="TEST-ID", help="写进机身的名称（≤19 ASCII）")
    ap.add_argument("--force", action="store_true", help="C9 已有 614 字节曲线时也覆盖")
    ap.add_argument("--yes", action="store_true", help="不问，直接写（危险）")
    ap.add_argument("--keep", action="store_true", help="写入后保留测试曲线；默认写回原内容")
    args = ap.parse_args(argv)

    ident = load_or_create()
    print(f"连接相机 Wi-Fi {args.host}:{args.port}")
    print(f"身份 {ident['host_name']} / {ident['host_id']}")
    try:
        cam = ptpip.PtpIpCamera.open(
            host=args.host, port=args.port,
            host_id=bytes.fromhex(ident["host_id"]),
            host_name=ident["host_name"],
            verbose=True,
        )
    except ptpip.PtpIpError as exc:
        print(f"× 连接失败：{exc}")
        return 8

    with cam:
        print(f"\n读取 C9（0x{C9_SLOT:02X}）…")
        try:
            before = cam.get_pict_ctrl(C9_SLOT)
        except ptpip.PtpIpError as exc:
            print(f"× C9 读取失败：{exc}")
            print("  这说明相机当前没有暴露 C9 这个自定义槽。")
            scan(cam)
            print("\n若上面只有 C1–C8（0xC9–0xD0），请先在相机菜单里创建 C9：")
            print("  照片拍摄菜单 → 管理优化校准 → 保存/编辑 → 保存到 C9")
            print("  创建后它会变成 36 字节的「仅参数」槽，再跑本脚本即可写入曲线。")
            return 3

        print(f"  C9 当前：{len(before)} 字节，{describe(before)}")
        OUT.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d_%H%M%S")
        bak = pl.save(OUT / f"backup_C9_wifi_{stamp}.bin", before)
        print(f"  已备份 → {bak.name}")

        name = clean_name(args.name)
        payload = pl.build_payload_614(np.linspace(0.0, 1.0, 256), name=name, family=0x05)
        print(f"\n将要写入：614 字节，名称 {name!r}，恒等曲线（不改变画面明暗）")

        if len(before) == pl.PAYLOAD_SIZE and not args.force:
            print("\nC9 里已经是一条 614 字节完整曲线（名称见上）。")
            print("写入会覆盖它；原内容已经备份。")
            if not args.yes:
                ans = input("仍要覆盖 C9？[y/N]: ").strip().lower()
                if ans != "y":
                    print("已取消，未写入。")
                    return 2
        elif not args.yes:
            ans = input("写入 C9？[y/N]: ").strip().lower()
            if ans != "y":
                print("已取消，未写入。")
                return 2

        print("写入中…（保持同一条连接）")
        try:
            cam.set_pict_ctrl(C9_SLOT, payload)
        except ptpip.PtpIpError as exc:
            print(f"× 写入被拒：{exc}")
            return 5

        time.sleep(0.4)
        try:
            back = cam.get_pict_ctrl(C9_SLOT)
        except ptpip.PtpIpError as exc:
            print(f"× 读回失败：{exc}")
            return 6

        if back == payload:
            print("\n✅ 读回 614 字节，逐字节完全一致。")

            if len(before) == pl.PAYLOAD_SIZE and not args.keep:
                print("正在写回 C9 原内容…")
                try:
                    cam.set_pict_ctrl(C9_SLOT, before)
                    time.sleep(0.4)
                    restored = cam.get_pict_ctrl(C9_SLOT)
                except ptpip.PtpIpError as exc:
                    print(f"⚠️ 恢复原内容失败：{exc}")
                    print(f"   原内容备份在 {bak.name}，可手动写回。")
                    return 9
                if restored == before:
                    print(f"✅ 已恢复 C9 原内容（{describe(before)}）。")
                else:
                    print(f"⚠️ 恢复后读回不一致（{len(restored)} 字节）。")
                    print(f"   原内容备份在 {bak.name}。")
                    return 9
            elif len(before) != pl.PAYLOAD_SIZE:
                print(f"C9 原为 {len(before)} 字节，无法用 0x90CD 原样恢复；")
                print(f"测试曲线已留在 C9，原内容备份在 {bak.name}。")
            else:
                print("测试曲线已保留在 C9（--keep）。")
            return 0

        print(f"\n⚠️ 读回 {len(back)} 字节，与写入内容不一致。")
        if len(back) == pl.PAYLOAD_SIZE:
            diffs = pl.diff_payloads(payload, back)
            print(f"  差异 {len(diffs)} 处，前 10 处：")
            for off, a, b in diffs[:10]:
                print(f"    0x{off:03X}: 写入 {a:02x} → 读回 {b:02x}")
            return 7
        print(f"  前 32 字节：{back[:32].hex(' ')}")
        return 7


if __name__ == "__main__":
    sys.exit(main())
