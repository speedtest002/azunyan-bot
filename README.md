# Azunyan Bot

[Mời Azunyan vào server của bạn](https://discord.com/oauth2/authorize?client_id=1229243192478662697)

---

## Các lệnh hiện có

- **tiện ích**: ping (check trễ), avatar (lấy ảnh đại diện), sleep (tính chu kỳ ngủ), calculate (máy tính), dictionary (tra từ điển), qr (tạo mã QR bank), note (ghi chú nhanh), chat (echo tin nhắn).
- **giải trí**: ai (chat Gemini), whatanime (tìm anime từ ảnh), kanji (tra chữ Kanji), song (tìm nhạc anime), omikuji (xin xăm đầu năm), xinxam (100 quẻ Quan Thánh).
- **admin**: role (quản lý role), partyrank (tạo Party Rank).

### AI agent

Ping bot kèm yêu cầu, không cần lệnh: `@Azunyan mute @ai_đó 10 phút`, hoặc reply một tin nhắn rồi gõ `@Azunyan mute thằng này`. Reply vào câu trả lời của bot để nói tiếp.

- Làm được: tra web, tính toán, tra từ điển/kanji/bài hát, ghi chú, đọc tin nhắn trong kênh, mute, kick, ban, role, xoá tin nhắn, ghim, slowmode.
- Người ra lệnh và bot đều phải có quyền Discord tương ứng, và role cao hơn người bị xử lý.
- Kick, ban, xoá tin nhắn luôn cần bấm xác nhận. Các hành động khác cần xác nhận khi AI đã đọc nội dung do người khác viết.
- Model và giới hạn nằm trong `agent_models.yaml`, API key nằm trong `.env`. Nội dung agent đọc được sẽ gửi tới nhà cung cấp model đang dùng.

---

## Cài đặt & Chạy

### Cách 1: Chạy từ source code
#### 1. Cài đặt `uv`
- **Windows (PowerShell):** 
```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```
- **Linux/macOS:** 
```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```
Hoặc xem thêm tại [uv document](https://docs.astral.sh/uv/getting-started/installation)

### 2. Setup
```bash
git clone https://github.com/speedtest002/azunyan-bot.git
cd azunyan-bot
uv sync
cp .env.example .env
```
Điền đầy đủ thông tin vào file `.env`

Prompt không nằm trong git. Đặt chúng ở `data/prompts/` (hoặc thư mục trong `PROMPTS_DIR`):

- Mỗi prompt dài là một file: `system.md` (tính cách), `search.md`, `no_search.md`, `agent_rules.md`, `agent_no_tools.md`.
- Các câu ngắn nằm trong `snippets.yaml`.
- Danh sách đầy đủ và các biến `$tên` bắt buộc nằm ở `REQUIRED` trong `core/prompts.py`. Thiếu prompt nào thì log sẽ ghi rõ.

Bot tự nạp lại khi file thay đổi. Khi chạy bằng image, mount thư mục `data` vào `/app/data`.
### 3. Chạy Bot
```bash
uv run python main.py
```
Hoặc dùng docker compose (yêu cầu máy đã cài [docker](https://docs.docker.com/engine/install/))
```bash
docker-compose up -d --build
```

### Cách 2: Hoặc dùng image từ GitHub Registry

```bash
docker pull ghcr.io/speedtest002/azunyan-bot:latest
docker run -d --name azunyan \
    --env-file .env \
    ghcr.io/speedtest002/azunyan-bot:latest
```
