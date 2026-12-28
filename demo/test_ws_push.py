"""测试 WebSocket 分时推送是否正常"""
import asyncio
import json
import sys
sys.stdout.reconfigure(encoding='utf-8')

async def test():
    try:
        import websockets
    except ImportError:
        print("需要安装 websockets: pip install websockets")
        return

    uri = "ws://127.0.0.1:5858/ws/market"
    print(f"连接 {uri}...")
    async with websockets.connect(uri) as ws:
        # 订阅 intraday
        sub = json.dumps({"action": "subscribe", "topic": "intraday", "codes": ["600519.SH"]})
        await ws.send(sub)
        print(f"已发送订阅")

        # 等待推送（最多等 10 秒）
        try:
            for i in range(5):
                msg = await asyncio.wait_for(ws.recv(), timeout=5.0)
                data = json.loads(msg)
                topic = data.get("topic", "?")
                code = data.get("code", "?")
                ts = data.get("ts", "?")
                print(f"[{i+1}] 收到: topic={topic}, code={code}, ts={ts}")
                if data.get("data"):
                    d = data["data"]
                    times = d.get("times", [])
                    prices = d.get("prices", [])
                    if times:
                        print(f"    数据: {len(times)}个点, 最新={times[-1]}, 价格={prices[-1] if prices else '?'}")
                    else:
                        print(f"    数据: {json.dumps(d)[:100]}")
        except asyncio.TimeoutError:
            print("超时未收到推送 - WS 推送可能有问题！")
        except Exception as e:
            print(f"错误: {e}")

asyncio.run(test())
