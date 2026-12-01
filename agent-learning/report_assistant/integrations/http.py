"""Java 业务接口共用的 HTTP 请求与响应检查。

只负责校验网关、发送 POST、解开 Java 的 {code/status, data} 响应包装。
登录和报告模块各自持有客户端及请求参数；本模块不保存 token 或业务响应。
所有对外异常使用本地固定文案，避免 URL 查询串、请求头和服务端正文进入日志。
"""

from urllib.parse import urlsplit

import httpx


TEST_API_BASE_URL = "https://testopen.beironsign.com"


class ReportApiError(RuntimeError):
    """可由终端显示的业务异常；suggest_reselect仅表示重选是否可能解决当前失败。"""

    def __init__(self, message, *, suggest_reselect=True, status_code=None):
        """只接收本地固定文案，不保存响应、URL、请求头或报告正文。"""
        super().__init__(message)
        self.suggest_reselect = suggest_reselect
        self.status_code = status_code


def validate_gateway(base_url):
    """返回去掉尾部斜杠的 HTTPS 网关地址，拒绝内嵌账号和查询参数。

    这里做通用地址检查，不限定业务环境；test 模式的固定网关限制在登录模块。
    不把非法原地址拼进异常，因为地址可能误含 token 或其他敏感信息。
    """
    try:
        parsed = urlsplit(base_url)
        valid = (parsed.scheme == "https" and parsed.hostname and not parsed.query
                 and not parsed.fragment and not parsed.username and not parsed.password)
        # 访问 port 属性会触发非法端口格式校验，避免等到发请求时才暴露错误。
        parsed.port
    except (ValueError, TypeError):
        valid = False
    if not valid:
        raise ReportApiError("REPORT_API_BASE_URL 必须是 HTTPS 业务网关，不能包含凭据或查询参数。")
    return base_url.rstrip("/")


def post_data(client, path, payload=None, *, params=None, form=None, operation="业务接口"):
    """发送 POST 并返回 data，统一处理 HTTP 状态、JSON 和业务成功码。

    payload用于JSON正文，params用于查询串；form用于@RequestParam表单，避免token进入URL。
    operation 由调用代码传入固定接口名称，仅用于定位失败阶段，不接收用户文本。
    HTTP 成功和业务成功分别校验；业务 code/status 为 200 才向上返回 data。
    """
    try:
        options = {'json': payload} if form is None else {'data': form}
        response = client.post(path, params=params, **options)
        response.raise_for_status()
    except httpx.HTTPStatusError as error:
        # 仅用标准HTTP状态选本地固定文案；异常对象可能携带URL、头与后端正文，
        # 不保存、不传入可展示异常，也不能把503服务故障误说成账号无权限。
        status = error.response.status_code
        if status == 401:
            detail = "登录状态未通过验证，请退出后重新登录。"
        elif status == 403:
            detail = "访问被拒绝，请核对当前账号的报告访问权限。"
        elif status == 404:
            detail = "服务未找到所请求的接口或报告，请稍后核实。"
        elif status == 408:
            detail = "服务响应超时，请稍后再试。"
        elif status == 429:
            detail = "请求暂时受限，请稍后再试。"
        elif 500 <= status <= 599:
            detail = "所在服务暂不可用，请稍后再试。"
        elif 300 <= status <= 399:
            detail = "暂不能直接访问，请退出后重新登录或稍后再试。"
        else:
            detail = "请求未成功，请稍后核实。"
        raise ReportApiError(f"{operation}{detail}", suggest_reselect=False, status_code=status) from None
    except httpx.HTTPError:
        raise ReportApiError(f"{operation}连接失败，请检查测试网关地址和网络。") from None
    try:
        result = response.json()
    except ValueError:
        raise ReportApiError(f"{operation}未返回 JSON，请检查网关路由。") from None
    if not isinstance(result, dict):
        raise ReportApiError(f"{operation}响应格式错误。")
    # 兼容现有 Java 响应的 code/status 两种字段；有 code 时以 code 为准。
    # 不显示后端 msg/message，也不自动重试登录等可能消费验证码的请求。
    if result.get("code", result.get("status")) != 200:
        code = result.get("code", result.get("status"))
        raise ReportApiError(f"{operation}拒绝请求，请检查验证码、登录有效期及当前账号权限。",
                             status_code=code if type(code) is int and code in {401, 403} else None)
    return result.get("data")
