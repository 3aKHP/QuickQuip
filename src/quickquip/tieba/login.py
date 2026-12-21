from __future__ import annotations

import asyncio

from quickquip.tieba.errors import TiebaServiceError
from quickquip.tieba.service import TiebaService


async def _main() -> int:
    # 独立 CLI 进程启动时初始化共享帖子池数据库。
    service = TiebaService()
    service.load()
    try:
        await service.interactive_login()
    except TiebaServiceError as exc:
        print(f"贴吧登录准备失败：{exc}")
        return 1
    return 0


def main() -> int:
    return asyncio.run(_main())


if __name__ == "__main__":
    raise SystemExit(main())
