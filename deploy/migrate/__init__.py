"""CaosBioGuard 迁移工具：备份、打包、直推目标机、恢复。

代码放在 ``deploy/migrate/``，生成的迁移包默认放在仓库根目录的
``migrations/``（已加入 .gitignore）。
"""

__all__ = ["FORMAT_VERSION"]

FORMAT_VERSION = 1
