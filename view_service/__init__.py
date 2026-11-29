"""联合排货视图的本地权限服务。

对外公开的入口集中在本包根部，测试与联调脚本只需 ``from view_service import ...``。
服务把资料授权拆成四层：

* sql 层：只接受 README 约定的只读 SQL 子集，无法解析即不可发布；
* column 层：角色按用途持有的列级许可；
* facility 层：角色的厂区范围，运行时再做行级过滤；
* withdrawal 层：仓点收回共享后对授权与缓存的即时影响。
"""

from .errors import (
    PermissionDeniedError,
    UnknownColumnError,
    UnknownViewError,
    UnsupportedSqlError,
    ViewServiceError,
)
from .lineage import Lineage, PhysicalColumn
from .policy import Blocker, Coverage
from .service import (
    AccessRecord,
    Materialization,
    PreviewReport,
    RevisionInfo,
    RunResult,
    ShareGrant,
    ViewService,
)
from .verified import VerifiedSourceError, load_verified_export

__all__ = [
    "AccessRecord",
    "Blocker",
    "Coverage",
    "Lineage",
    "Materialization",
    "PermissionDeniedError",
    "PhysicalColumn",
    "PreviewReport",
    "RevisionInfo",
    "RunResult",
    "ShareGrant",
    "UnsupportedSqlError",
    "UnknownColumnError",
    "UnknownViewError",
    "VerifiedSourceError",
    "ViewService",
    "ViewServiceError",
    "load_verified_export",
]
