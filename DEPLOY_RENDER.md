# EchoEar 桌面工作副驾 · Render 永久免费远程部署指南

部署完成后，即使 **Mac 关机或不在身边**，只要 EchoEar 连上公司、家里或手机热点 Wi-Fi，即可 24 小时使用：
- **双向查单位电话（348 人）**
- **会议倒计时提醒**
- **你的大模型 AI 语音问答**（云端语音识别：硅基流动免费 `SenseVoiceSmall`；云端播报：微软免费神经语音 `edge-tts`）

> 隐私保障：`.gitignore` 和 `.dockerignore` 已严格屏蔽 `mac_hub/config.json`、`org_directory_import.csv`、`hub.log`，**绝不会把单位通讯录和 API Key 上传到代码仓库**。

---

## 第 1 步：把本目录推到你的私有 GitHub 仓库（1 分钟）

1. 打开 https://github.com/new 创建一个 **Private（私有）** 仓库（例如命名为 `echoear-work-hub`），不要勾选 README。
2. 在 Mac 终端运行（把 `<你的仓库地址>` 换成刚建的 HTTPS 地址）：

```zsh
cd /Users/wangxufeng/.gemini/antigravity/scratch/esp32-echoear-work
git remote add origin <你的仓库地址>
git push -u origin main
```

---

## 第 2 步：免费领一个硅基流动 API Key（用于云端中文语音识别）

1. 打开 https://cloud.siliconflow.cn 注册/登录 → 左侧 **API 密钥** → 新建一个 Key（`sk-...`）。
2. `FunAudioLLM/SenseVoiceSmall` 语音识别模型在硅基流动**免费开放**，国内直连速度快、中文人名和分机数字识别非常准。

---

## 第 3 步：（可选但强烈推荐）建一个免费私有 GitHub Gist 永久存数据

Render 免费版容器重启后会清空临时磁盘，配好私有 Gist 后，348 人电话本与配置重启自动秒级恢复：

1. 打开 https://gist.github.com → 文件名填 `echoear_config.json`，内容填 `{}` → 点 **Create secret gist**（私有 Gist）。
2. 复制浏览器地址栏最后那串长 ID（这就是 `GIST_ID`）。
3. 打开 https://github.com/settings/tokens/new → 勾选 **`gist`** 权限 → 生成 Token（这就是 `GITHUB_TOKEN`）。

---

## 第 4 步：在 Render 免费上线（无需信用卡，2 分钟）

1. 打开 https://dashboard.render.com 用 GitHub 登录。
2. 点击右上角 **New +** → **Blueprint** → 选中刚建的私有仓库 `echoear-work-hub`（会自动识别 `render.yaml` 和 `Dockerfile`）。
3. 填写环境变量：
   - `ADMIN_PASSWORD`：设置你自己的远程网页登录密码（保护单位通讯录不被外人看到）。
   - `DEVICE_TOKEN`：Render 会自动生成随机高强度密钥（留空自动生成即可）。
   - `SILICONFLOW_API_KEY`：粘贴第 2 步领的硅基流动 Key。
   - `GIST_ID`、`GITHUB_TOKEN`：粘贴第 3 步的私有 Gist 信息（选填，填上则永久不丢数据）。
4. 点击 **Apply** 等待约 2～3 分钟构建完成，你会得到类似 `https://echoear-work-hub-xxxx.onrender.com` 的永久免费 HTTPS 地址。

---

## 第 5 步：1 秒导入你的 348 位联系人与大模型配置

1. 打开你的 Render 网址 → 输入刚才设的 `ADMIN_PASSWORD` 登录。
2. 在卡片 4 右上角点击 **「导入 config.json」**，直接选择你 Mac 本机的：
   `/Users/wangxufeng/.gemini/antigravity/scratch/esp32-echoear-work/mac_hub/config.json`
3. 导入成功后，348 人电话本、你的大模型 API Key 和系统提示词会立刻在云端生效（并自动同步到你的私有 Gist）！
4. 复制网页顶部显示的 **`EchoEar OTA 地址`**（格式为 `https://xxx.onrender.com/xiaozhi/ota/?token=xxx`）。

---

## 第 6 步：一键把 EchoEar 切换到远程地址（15 秒快刷，不丢 Wi-Fi）

插上 EchoEar，在 Mac 终端运行（或把网址发给我，我直接帮你刷）：

```zsh
/Users/wangxufeng/.gemini/antigravity/scratch/esp32-echoear-work/switch_echoear_url.sh "https://你的服务.onrender.com/xiaozhi/ota/?token=你的密钥"
```

> 随时想切回 Mac 局域网，只需运行：
> `/Users/wangxufeng/.gemini/antigravity/scratch/esp32-echoear-work/switch_echoear_url.sh local`
