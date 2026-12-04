"""Render a two-minute Chinese demo from successful Compose and evaluation evidence."""

import argparse
import json
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import imageio_ffmpeg
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[1]
WIDTH, HEIGHT = 1280, 720
BACKGROUND = "#101829"
PANEL = "#19263B"
INK = "#F0F4FA"
MUTED = "#B1C0D3"
ACCENT = "#5EE0B5"


def wrapped(draw, value, font, width):
    lines = []
    for paragraph in str(value).splitlines():
        line = ""
        for char in paragraph:
            if line and draw.textlength(line + char, font=font) > width:
                lines.append(line)
                line = char
            else:
                line += char
        lines.append(line)
    return lines


def block(draw, value, font, x, y, width, color, line_height):
    for line in wrapped(draw, value, font, width):
        draw.text((x, y), line, font=font, fill=color)
        y += line_height
    return y


def scenes(trace, sqlite, postgres):
    ready = trace["services_ready"]
    question = trace["clarification"]
    submission = trace["authorization_and_submission"]
    approved = trace["approval"]
    timeout = trace["response_timeout"]
    crash = trace["worker_crash"]
    recovered = trace["recovered"]
    return [
        (
            16,
            "电商售后工单 Agent",
            "从自然语言退款申请到可靠的后台执行",
            [
                "FastAPI 接收请求，LangGraph 补问并调用查单逻辑。",
                "PostgreSQL 保存审批、任务和模拟支付流水。",
                "Docker Compose 提供可复现的运行环境。",
            ],
            [
                ("API version", ready["version"]),
                ("Alembic", ready["migration"]),
                ("Swagger", f"HTTP {ready['docs_http']}"),
                ("模式", "离线规则 · 模拟退款"),
            ],
        ),
        (
            20,
            "补问与订单权限",
            "POST /refund-intake",
            [
                "Alice 提交「到货时破损，我想退款」，Agent 返回补问。",
                "Bob 尝试提供 Alice 的订单号时被拦截。",
                "Alice 补齐订单号，业务规则检查签收日期。",
            ],
            [
                ("Agent 问题", question["question"]),
                ("退款原因", question["draft"]["reason"]),
                ("订单号", submission["order_id"]),
                ("Bob 越权", f"HTTP {submission['other_customer_http']}"),
                ("超期订单", f"HTTP {submission['expired_http']}"),
            ],
        ),
        (
            19,
            "审批与自动入队",
            "POST /refund-requests/{id}/decision",
            [
                "系统计算全额可退金额，客户发起申请。",
                "客服批准退款，在同一事务中创建任务。",
                "重复审批返回已有决定，保留一条任务。",
            ],
            [
                ("申请状态", submission["status"]),
                ("退款金额", f"¥{submission['amount_cents'] / 100:.2f}"),
                ("客户尝试审批", f"HTTP {approved['customer_approval_http']}"),
                ("重复审批一致", str(approved["same_decision"]).lower()),
                ("任务状态", approved["job_status"]),
            ],
        ),
        (
            22,
            "故障 1 · 支付响应超时",
            "独立支付事务已经提交",
            [
                "模拟支付提交后主动注入 TimeoutError。",
                "此时数据库里有一条支付流水，本地回执尚未生成。",
                "Worker 进入排队重试，同一个幂等键继续使用。",
            ],
            [
                ("幂等键", timeout["payment_key"]),
                ("支付流水条数", timeout["payments"]),
                ("查询回执", f"HTTP {timeout['receipt_http']}"),
                ("任务状态", timeout["job_status"]),
                ("异常", timeout["last_error"]),
            ],
        ),
        (
            20,
            "故障 2 · Worker 异常退出",
            "重新领取后，在写回执前退出",
            [
                "第二次尝试复用已有支付流水。",
                "一次性 Worker 以退出码 137 结束。",
                "重建 Compose 容器，新 Worker 等待租约到期后恢复。",
            ],
            [
                ("退出码", crash["exit_code"]),
                ("任务状态", crash["job_status"]),
                ("尝试次数", crash["attempts"]),
                ("支付流水条数", crash["payments"]),
                ("PostgreSQL 已重建", str(recovered["database_recreated"]).lower()),
            ],
        ),
        (
            23,
            "恢复完成 · 只有一笔退款",
            "最终数据库与评测结果",
            [
                "第三次领取读取已确认的支付流水，补齐回执及审计。",
                "审批、任务、支付流水、退款回执各一条。",
                "30 条人工标注工单在两种数据库独立评测。",
            ],
            [
                ("最终工单", recovered["ticket_status"]),
                ("退款回执", recovered["receipt"]),
                ("决策 | 任务 | 支付 | 回执", recovered["counts"]),
                ("SQLite 评测", f"{sqlite['passed']}/{sqlite['total']}"),
                ("PostgreSQL 评测", f"{postgres['passed']}/{postgres['total']}"),
            ],
        ),
    ]


def draw_scene(scene, number, total, regular, bold):
    _, title, subtitle, explanation, evidence = scene
    image = Image.new("RGB", (WIDTH, HEIGHT), BACKGROUND)
    draw = ImageDraw.Draw(image)
    small = ImageFont.truetype(regular, 19)
    normal = ImageFont.truetype(regular, 29)
    value_font = ImageFont.truetype(bold, 26)
    header = ImageFont.truetype(bold, 48)
    draw.text((60, 37), "AFTERSALES AGENT · v0.4.0", font=small, fill=ACCENT)
    draw.text((WIDTH - 146, 37), f"{number:02}/{total:02}", font=small, fill=MUTED)
    draw.text((60, 90), title, font=header, fill=INK)
    draw.text((62, 158), subtitle, font=normal, fill=MUTED)
    draw.line((60, 217, 1220, 217), fill="#334359", width=2)
    y = 258
    for part in explanation:
        draw.ellipse((65, y + 12, 76, y + 23), fill=ACCENT)
        y = block(draw, part, normal, 94, y, 430, INK, 43) + 22
    if y > 645:
        raise ValueError(f"Explanation too tall: {title}")

    draw.rounded_rectangle((565, 244, 1220, 638), radius=17, fill=PANEL)
    draw.text((598, 267), "实测请求与数据库记录", font=small, fill=ACCENT)
    y = 307
    for label, value in evidence:
        draw.text((600, y), label, font=small, fill=MUTED)
        y = block(draw, value, value_font, 600, y + 22, 590, INK, 31) + 6
    if y > 645:
        raise ValueError(f"Evidence too tall: {title}")
    draw.text((60, 669), "基于 Docker 实际验收记录 · 支付为本地模拟", font=small, fill=MUTED)
    for index in range(total):
        x = 950 + index * 45
        draw.rounded_rectangle(
            (x, 675, x + 38, 680), radius=2, fill=ACCENT if index < number else "#334359"
        )
    return image


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--results", type=Path, default=ROOT / "docs/results")
    parser.add_argument("--output", type=Path, default=ROOT / "docs/demo.mp4")
    parser.add_argument("--font", default=r"C:\Windows\Fonts\msyh.ttc")
    parser.add_argument("--bold", default=r"C:\Windows\Fonts\msyhbd.ttc")
    args = parser.parse_args()
    trace = json.loads((args.results / "compose-smoke.json").read_text(encoding="utf-8"))
    if trace["status"] != "passed":
        raise ValueError("Compose smoke must pass before rendering a demo")
    evidence = {step["label"]: step["evidence"] for step in trace["steps"]}
    sqlite = json.loads((args.results / "eval-sqlite.json").read_text(encoding="utf-8"))
    postgres = json.loads((args.results / "eval-postgresql.json").read_text(encoding="utf-8"))
    slides = scenes(evidence, sqlite, postgres)
    args.output.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory() as raw_directory:
        directory = Path(raw_directory)
        playlist = []
        for number, scene in enumerate(slides, 1):
            filename = f"scene-{number}.png"
            draw_scene(scene, number, len(slides), args.font, args.bold).save(directory / filename)
            playlist.extend([f"file '{filename}'", f"duration {scene[0]}"])
        playlist.append(f"file 'scene-{len(slides)}.png'")
        manifest = directory / "concat.txt"
        manifest.write_text("\n".join(playlist) + "\n", encoding="utf-8")
        subprocess.run(
            [
                imageio_ffmpeg.get_ffmpeg_exe(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(manifest),
                "-t",
                str(sum(s[0] for s in slides)),
                "-vf",
                "fps=24",
                "-c:v",
                "libx264",
                "-preset",
                "fast",
                "-crf",
                "19",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(args.output.resolve()),
            ],
            check=True,
        )
    print(f"Created {args.output} ({sum(scene[0] for scene in slides)} seconds)")


if __name__ == "__main__":
    main()
