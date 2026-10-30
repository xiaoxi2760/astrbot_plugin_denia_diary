"""适配层出口：只暴露工厂、应用对象与契约错误。"""

from .app import CompanionApplication
from .bootstrap import CompanionError, create_application

__all__ = ["CompanionApplication", "CompanionError", "create_application"]
