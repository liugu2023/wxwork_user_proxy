# WxWork User Proxy

一个独立的轻量后端服务，用于给本地 Nekro/NA 实例提供：

- 企业微信 `userid -> 用户名`
- 固定出口 IP
- 最小化暴露面

服务只提供一个接口：

- `POST /api/wxwork/user/resolve`

## 场景

适用于以下情况：

- 本地家庭宽带出口 IP 不固定
- 企业微信自建应用需要配置可信 IP
- 不希望让本地主服务直接访问企业微信通讯录接口

## 功能

- 通过企业微信官方 `gettoken` + `user/get` 查询成员姓名
- 使用实例 ID 白名单 + 时间戳 + HMAC-SHA256 进行请求鉴权
- 提供失败短期退避缓存，避免连续打爆上游

## 目录结构

```text
wxwork_user_proxy/
├── server.py
├── config.example.json
├── requirements.txt
└── LICENSE
```

## 安装

建议使用独立的 Python 虚拟环境。

```bash
cd wxwork_user_proxy
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 配置

复制配置文件：

```bash
cp config.example.json config.json
```

配置项说明：

- `corp_id`
  企微企业 ID（CorpID）
- `app_secret`
  具备通讯录读取权限的自建应用 Secret
- `shared_secret`
  与本地 NA 实例共享的签名密钥
- `allowed_instance_ids`
  允许访问本服务的实例 ID 白名单
- `host`
  监听地址
- `port`
  监听端口
- `timeout_seconds`
  调用企业微信官方接口的超时秒数
- `signature_window_seconds`
  签名时间戳允许偏差，默认 60 秒

## 启动

```bash
cd wxwork_user_proxy
source .venv/bin/activate
python server.py --config ./config.json
```

## 接口

### `POST /api/wxwork/user/resolve`

请求头：

- `X-Nekro-Instance-Id`
- `X-Nekro-Timestamp`
- `X-Nekro-Signature`

请求体：

```json
{
  "user_id": "LiuGuanYu"
}
```

成功响应：

```json
{
  "ok": true,
  "user_id": "LiuGuanYu",
  "user_name": "刘冠宇",
  "source": "wxwork_user_get",
  "error": ""
}
```

失败响应：

```json
{
  "ok": false,
  "user_id": "LiuGuanYu",
  "user_name": "",
  "source": "wxwork_user_get",
  "error": "user/get failed: ..."
}
```

## 鉴权机制

签名内容：

```text
instance_id + "\n" + timestamp + "\n" + request_body_json
```

签名算法：

- `HMAC-SHA256(shared_secret, message)`

服务端校验：

- 实例 ID 是否在白名单中
- 时间戳是否在允许窗口内
- HMAC 签名是否匹配

## 与本地 NA 的对接

本地 `wxwork` 适配器建议配置：

- `USER_INFO_LOOKUP_MODE=proxy`
- `USER_INFO_PROXY_URL=https://your-host/api/wxwork/user/resolve`
- `USER_INFO_PROXY_SHARED_SECRET=<same as proxy>`

本地请求时需携带实例 ID、时间戳和签名。

## 注意

- 本项目是独立服务，不依赖 Nekro/NA 运行环境
- 不提供全量通讯录导出或模糊搜索
- 仅建议暴露这一条最小接口
