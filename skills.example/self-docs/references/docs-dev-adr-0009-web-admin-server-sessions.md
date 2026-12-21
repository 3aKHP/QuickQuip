<!-- Generated from docs/dev/adr/0009-web-admin-server-sessions.md; do not edit -->

---
status: Accepted
superseded_by: []
---

# ADR-0009：通过服务端会话保护管理接口

- 记录日期：2026-10-23
- 原始决策日期：未确认；会话鉴权实现记录为 2026-04-16

## 背景

管理后台采用同源 Vue SPA 与 FastAPI。部署者可以通过本地连接、SSH 隧道或反向代理访问后台，业务管理接口需要在这些部署方式下拥有一致的登录和退出语义。

管理口令承担登录校验，后续访问还需要可撤销、可过期的凭证。

## 决定

登录成功后由服务端创建随机会话，通过 HttpOnly Cookie 交给浏览器，管理接口在服务端校验会话。SQLite 保存会话状态，退出或过期使对应会话失效。

Cookie 的作用路径、SameSite 与 Secure 策略随后台访问方式配置。反向代理可以增加外层访问控制，应用层继续独立保护业务接口。

## 方案与理由

历史方案比较过在浏览器保存长期 Bearer Token。该形态会让长期凭证进入前端脚本环境，服务端退出和失效也需要额外机制。服务端会话适合现有同源 SPA，可以集中管理续期、撤销和路由授权。

Cookie 鉴权要求服务端同时维护跨站请求和代理信任条件；这些条件由后台访问契约说明。

## 后续加固

2026-10-20 合并的 PR #307 为会话增加存储哈希、绝对寿命及登录限流等保护。当前数据库保存会话标识的哈希，活动续期受绝对寿命约束。这些加固延续服务端持有会话状态的选择。

## 影响

前端通过登录状态与鉴权错误驱动界面，权限判断由后端执行。新增业务接口需要接入统一鉴权依赖；反向代理配置与 Cookie 属性需要在实际访问方式下保持一致。

本记录中的管理会话用于后台授权，LLM 业务 Session 的生命周期见 [ADR-0002](0002-business-session-identity.md)。

## 依据与相关契约

- [会话鉴权实现提交](https://github.com/3aKHP/QuickQuip/commit/9e13342)
- [PR #307：后台安全加固](https://github.com/3aKHP/QuickQuip/pull/307)
- [后台鉴权与代理配置](../../admin/web-admin.md#鉴权结构)
- [鉴权实现](../../../src/quickquip/app/web/auth.py)、[业务 Session](0002-business-session-identity.md)
