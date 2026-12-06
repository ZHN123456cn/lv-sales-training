"""前端静态资源与 SPA 回退路由。

单独成模块的原因：这段逻辑必须在测试里能独立验证，而 CI 的单元测试
job 跑在 `npm run build` **之前**——那时 `frontend/dist` 还不存在，
`backend/main.py` 里的挂载分支根本不会执行，挂在前端构建之后的断言
等于没验证。抽成函数后，测试自己造一个临时 dist 目录即可覆盖。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles


def register_spa(app: FastAPI, dist_dir: Path) -> bool:
    """把前端静态资源和 SPA 回退挂到 app 上。

    返回是否真的挂载了（dist 目录不存在时返回 False）。
    """
    if not dist_dir.is_dir():
        return False

    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    index_file = dist_dir / "index.html"

    @app.get("/{full_path:path}")
    async def serve_frontend(full_path: str):
        """SPA 回退：所有非 API 路由返回 index.html。"""
        # API 路由不走这里（已被前面的路由匹配）。
        #
        # 但"没匹配上"有两种情况，混在一起会害人：
        #   1) 路径拼错（/api/traine typo）
        #   2) 方法用错（/api/knowledge/search 是 POST，用 GET 调）
        # 这两种以前都落到这里，返回 index.html + HTTP 200。浏览器拿到的是
        # 一坨 HTML，前端 res.json() 报 "Unexpected token <"，真正的错因
        # （URL 写错 / 方法写错）被藏起来了。API 路径一律回 404 JSON。
        if full_path.startswith("api/"):
            return JSONResponse(
                status_code=404,
                content={"detail": f"接口不存在：/{full_path}"},
            )
        file_path = dist_dir / full_path
        if full_path and file_path.is_file():
            return FileResponse(file_path)
        if index_file.is_file():
            return FileResponse(index_file)
        return JSONResponse(status_code=404, content={"detail": "前端未构建"})

    return True
