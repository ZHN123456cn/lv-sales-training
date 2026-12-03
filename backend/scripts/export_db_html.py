"""把 MySQL 六张业务表导出成一个单文件 HTML（双击即看，像 Excel）。

用法：
    python backend/scripts/export_db_html.py
输出：
    data/db_view.html
"""

from __future__ import annotations

import html
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from backend import database as db  # noqa: E402

TABLES = {
    "sales_trainees": "学员",
    "scenarios": "训练场景",
    "customer_profiles": "客户人设",
    "sessions": "演练会话",
    "turns": "逐轮对话",
    "coach_reports": "教练报告",
}

CSS = """
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
       background: #f6f5f3; color: #1a1a1a; }
header { background: #1a1a1a; color: #fff; padding: 20px 28px; }
header h1 { margin: 0 0 6px; font-size: 20px; font-weight: 600; letter-spacing: .3px; }
header p { margin: 0; font-size: 13px; color: #b8b0a4; }
nav { display: flex; gap: 8px; flex-wrap: wrap; padding: 16px 28px; background: #fff;
      border-bottom: 1px solid #e2ddd4; position: sticky; top: 0; z-index: 10; }
nav button { border: 1px solid #d8d2c6; background: #fff; color: #444; padding: 7px 14px;
             border-radius: 6px; cursor: pointer; font-size: 13px; transition: .15s; }
nav button:hover { border-color: #b8860b; }
nav button.active { background: #1a1a1a; color: #fff; border-color: #1a1a1a; }
main { padding: 20px 28px 60px; }
section { display: none; }
section.active { display: block; }
.meta { font-size: 13px; color: #6b6459; margin-bottom: 12px; }
.meta b { color: #1a1a1a; }
.wrap { overflow: auto; max-height: 76vh; border: 1px solid #e2ddd4; border-radius: 8px;
        background: #fff; }
table { border-collapse: collapse; width: 100%; font-size: 12.5px; }
th { position: sticky; top: 0; background: #2a2a2a; color: #fff; text-align: left;
     padding: 9px 12px; white-space: nowrap; font-weight: 500; z-index: 2; }
td { padding: 8px 12px; border-bottom: 1px solid #f0ece4; vertical-align: top;
     max-width: 420px; word-break: break-word; white-space: pre-wrap; line-height: 1.5; }
tr:nth-child(even) td { background: #fbfaf8; }
tr:hover td { background: #f5efdf; }
td.num { text-align: right; font-variant-numeric: tabular-nums; color: #6b6459; }
.long { max-height: 120px; overflow: auto; display: block; }
.tag { display: inline-block; padding: 1px 7px; border-radius: 10px; font-size: 11px; }
.tag.ok { background: #e3f5e8; color: #1e7a3c; }
.tag.active { background: #fff3d6; color: #a66a00; }
.tag.aborted { background: #fdeaea; color: #b33030; }
"""

JS = """
const btns = document.querySelectorAll('nav button');
const secs = document.querySelectorAll('section');
btns.forEach(b => b.addEventListener('click', () => {
  btns.forEach(x => x.classList.remove('active'));
  secs.forEach(x => x.classList.remove('active'));
  b.classList.add('active');
  document.getElementById(b.dataset.t).classList.add('active');
}));
"""


def esc(v: object) -> str:
    if v is None:
        return '<span style="color:#bbb">NULL</span>'
    return html.escape(str(v))


def fmt_cell(col: str, val: object) -> str:
    if val is None:
        return esc(None)
    text = str(val)
    if col == "status":
        cls = {"completed": "ok", "active": "active", "aborted": "aborted"}.get(text, "")
        return f'<span class="tag {cls}">{html.escape(text)}</span>'
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return f'<td class="num">{esc(val)}</td>'
    if len(text) > 200:
        return f'<td><span class="long">{html.escape(text)}</span></td>'
    return f"<td>{html.escape(text)}</td>"


def build() -> Path:
    blocks: list[str] = []
    nav: list[str] = []
    first = True
    with db.get_conn() as conn, conn.cursor() as cur:
        for idx, (table, label) in enumerate(TABLES.items()):
            cur.execute(f"SELECT * FROM `{table}`")
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
            nav.append(
                f'<button data-t="t{idx}" class="{"active" if first else ""}">'
                f"{label} · {len(rows)}</button>"
            )
            th = "".join(f"<th>{html.escape(c)}</th>" for c in cols)
            body = []
            for r in rows:
                cells = []
                for c, v in zip(cols, r):
                    if c == "status" and v is not None:
                        cls = {"completed": "ok", "active": "active", "aborted": "aborted"}.get(str(v), "")
                        cells.append(f'<td><span class="tag {cls}">{html.escape(str(v))}</span></td>')
                    elif isinstance(v, (int, float)) and not isinstance(v, bool):
                        cells.append(f'<td class="num">{esc(v)}</td>')
                    elif isinstance(v, str) and len(v) > 200:
                        cells.append(f'<td><span class="long">{html.escape(v)}</span></td>')
                    else:
                        cells.append(f"<td>{esc(v)}</td>")
                body.append("<tr>" + "".join(cells) + "</tr>")
            blocks.append(
                f'<section id="t{idx}" class="{"active" if first else ""}">'
                f'<div class="meta">表 <b>{table}</b>（{label}）· 共 <b>{len(rows)}</b> 行 · {len(cols)} 列</div>'
                f'<div class="wrap"><table><thead><tr>{th}</tr></thead>'
                f"<tbody>{''.join(body)}</tbody></table></div></section>"
            )
            first = False

    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<title>LV 销售培训 · 数据库浏览</title><style>{CSS}</style></head>
<body>
<header><h1>LV 销售培训 · 数据库浏览</h1>
<p>MySQL · lv_sales_training · 6 张业务表 · 只读视图</p></header>
<nav>{''.join(nav)}</nav>
<main>{''.join(blocks)}</main>
<script>{JS}</script>
</body></html>"""

    out = Path(__file__).resolve().parents[2] / "data" / "db_view.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(doc, encoding="utf-8")
    return out


if __name__ == "__main__":
    path = build()
    print(f"已生成：{path}")
    print(f"双击打开即可浏览（{path.stat().st_size // 1024} KB）")
