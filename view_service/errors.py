"""权限服务的错误类型。

每个拒绝都带 ``layer``，预览接口据此说明阻碍落在哪一层；面向读者的报错只包含
与该读者本人有关的提示，不夹带其他厂区或其他用户的授权细节。
"""


class ViewServiceError(Exception):
    """所有服务端错误的基类。"""

    layer = "service"

    def __init__(self, message, *, layer=None, subjects=None):
        super().__init__(message)
        if layer is not None:
            self.layer = layer
        self.subjects = list(subjects or [])


class UnsupportedSqlError(ViewServiceError):
    """SQL 超出约定的只读子集，定义无法核实，不能对外发布。"""

    layer = "sql"


class UnknownColumnError(ViewServiceError):
    """引用了表策略里不存在或不可解释的列。"""

    layer = "column"


class UnknownViewError(ViewServiceError):
    """引用了未登记的视图或版本。"""

    layer = "view"


class PermissionDeniedError(ViewServiceError):
    """读者或作者当前角色/用途/厂区不满足要求。"""

    def __init__(self, message, *, layer, login=None, blockers=None):
        super().__init__(message, layer=layer)
        self.login = login
        self.blockers = list(blockers or [])


class VerifiedSourceError(ViewServiceError):
    """来源记录验签或出处核对失败。"""

    layer = "source"
