"""CSRF 防护测试（对应 governance/代码质量审查SPEC C2：实盘端点无鉴权 + 无 CSRF）

验证 create_app 的 before_request 对写方法（POST/PUT/DELETE/PATCH）的 Origin/Referer 校验：
  - 同源 Origin 放行
  - 恶意 Origin 拒绝（403）
  - 无 Origin 的本地工具调用放行
  - 无 Origin 但 Referer 来自恶意站 拒绝（403）
  - GET 不受 CSRF 影响
"""
import pytest

pytestmark = pytest.mark.unit

from client.app.server import create_app


@pytest.fixture
def client(monkeypatch):
    app = create_app()
    app.config["TESTING"] = True
    # mock 掉 confirm_proposal，避免测试触碰真实数据库/下单
    import client.services.order_proposal as op
    monkeypatch.setattr(op, "confirm_proposal",
                        lambda pid: {"ok": False, "msg": "mock 提案不存在"})
    return app.test_client()


_CONFIRM = "/api/local/account/order-proposals/999999/confirm"
# test_client 默认 Host 为 localhost，故同源 Origin 取 http://localhost；
# 生产环境下该值由 request.host（浏览器同源策略保证）动态决定
_OWN_ORIGIN = "http://localhost"


class TestCsrfProtection:

    def test_same_origin_post_allowed(self, client):
        """同源 Origin 放行到业务层（mock 返回 400 提案不存在，而非 403）"""
        r = client.post(_CONFIRM, headers={"Origin": _OWN_ORIGIN})
        assert r.status_code == 400

    def test_local_loopback_origin_allowed(self, client):
        """本机回环 Origin(任意端口, 如 Vite dev 5173)放行到业务层"""
        r = client.post(_CONFIRM, headers={"Origin": "http://127.0.0.1:5173"})
        assert r.status_code == 400
        r2 = client.post(_CONFIRM, headers={"Origin": "http://localhost:5173"})
        assert r2.status_code == 400

    def test_local_loopback_referer_allowed(self, client):
        """本机回环 Referer(Vite dev)放行到业务层"""
        r = client.post(_CONFIRM, headers={"Referer": "http://127.0.0.1:5173/#/strategy"})
        assert r.status_code == 400

    def test_cross_origin_post_rejected(self, client):
        """跨站表单 POST 携带恶意 Origin，必须 403"""
        r = client.post(_CONFIRM, headers={"Origin": "https://evil.example.com"})
        assert r.status_code == 403

    def test_post_without_origin_allowed(self, client):
        """本地工具/curl 无 Origin 头，放行到业务层"""
        r = client.post(_CONFIRM)
        assert r.status_code == 400

    def test_cross_origin_referer_rejected(self, client):
        """无 Origin 但 Referer 来自恶意站（跨站 form 场景）必须 403"""
        r = client.post(_CONFIRM, headers={"Referer": "https://evil.example.com/steal"})
        assert r.status_code == 403

    def test_same_origin_referer_allowed(self, client):
        """同站 Referer 放行"""
        r = client.post(_CONFIRM, headers={"Referer": f"{_OWN_ORIGIN}/#/positions"})
        assert r.status_code == 400

    def test_get_not_affected(self, client):
        """GET 请求不受 CSRF 校验影响"""
        r = client.get("/api/health", headers={"Origin": "https://evil.example.com"})
        assert r.status_code == 200

    def test_connect_endpoint_protected(self, client):
        """手动连接端点同样受 CSRF 保护（恶意 Origin 在业务前拦截）"""
        r = client.post("/api/local/account/connect",
                        headers={"Origin": "https://evil.example.com"})
        assert r.status_code == 403
