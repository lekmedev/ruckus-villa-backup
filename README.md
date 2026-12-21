# Ruckus Villa Backup

Công cụ Python tự động sao lưu (backup) cấu hình **running-config** của các switch Ruckus ICX (ICX7150-C12-POE) tại khu villa qua Telnet/SSH, phát hiện thay đổi bằng hash, lưu lịch sử phiên bản và sinh thêm bản `paste-ready` để khôi phục nhanh khi cần.

## Tính năng

- Kết nối từng switch bằng `netmiko` (mặc định `ruckus_fastiron_telnet`), lấy `show running-config`.
- Chuẩn hoá cấu hình (bỏ header, `ver ...`, dòng `!`, blank line) rồi băm SHA-256 để so sánh.
- Chỉ tạo phiên bản mới khi cấu hình **thực sự thay đổi** (`CHANGED`); không đổi → `UNCHANGED`.
- Sinh file `paste_ready/` đã bọc sẵn `configure terminal` … `end`, bỏ các khối `stack unit`, `module`, `stack-port` để dán trực tiếp lên thiết bị khi restore.
- Ghi lịch sử vào `state/backup_state.json`, tự dọn lịch sử cũ (giữ tối đa `MAX_VERSIONS = 12` phiên bản / switch).
- Tự import các backup cũ (nếu thư mục `backup/` đã có file từ trước) vào state.
- Retry 2 lần/switch, ghi log chi tiết vào `logs/backup.log`.
- Gửi báo cáo tổng hợp lên Discord webhook (tuỳ chọn, cấu hình bằng biến `DISCORD_WEBHOOK_URL` trong `main.py`).

## Cấu trúc thư mục

```
.
├── main.py                 # Toàn bộ logic backup
├── connections.yaml        # Danh sách switch: name, protocol, ip, port, username, password
├── requirements.txt
├── backup/                 # Bản running-config thô, tên <MODEL>_<name>_<ip>_<timestamp>.txt
├── paste_ready/            # Bản đã làm sạch để paste khi restore
├── state/backup_state.json # Hash hiện tại + lịch sử phiên bản từng switch
└── logs/backup.log         # Log chạy (tự tạo, không commit)
```

## Yêu cầu

- Python 3.9+
- Kết nối mạng tới các switch (Telnet 23 hoặc SSH 22)
- Các gói: `netmiko`, `requests`, `PyYAML`

```bash
pip install -r requirements.txt
```

## Cấu hình

### `connections.yaml`

Mỗi entry là một switch:

```yaml
connections:
  - name: "Villa 01"
    protocol: telnet
    ip: 10.8.10.119
    port: 23
    username: null
    password: null
  - name: "Villa 16"
    protocol: ssh
    ip: 10.8.10.133
    port: 22
    username: super
    password: <PASSWORD>
```

- `username`/`password` để `null` nếu switch không yêu cầu đăng nhập (Telnet mở).
- Có thể thêm `device_type` để ghi đè mặc định (`ruckus_fastiron_telnet`), hoặc `secret`, `timeout`, `conn_timeout` nếu cần.

> ⚠️ Mật khẩu trong repo này đã được xoá (`null`). Điền lại giá trị thật trên máy chạy, đừng commit lên git.

### Tham số trong `main.py`

| Biến | Mặc định | Ý nghĩa |
|---|---|---|
| `MAX_VERSIONS` | `12` | Số phiên bản tối đa giữ lại mỗi switch |
| `RETRY_COUNT` | `2` | Số lần thử lại khi lỗi kết nối/đọc cấu hình |
| `RETRY_DELAY` | `5` | Giây chờ giữa các lần retry |
| `DISCORD_WEBHOOK_URL` | `""` | Webhook Discord nhận báo cáo (để trống = tắt) |
| `DEFAULT_DEVICE_TYPE` | `ruckus_fastiron_telnet` | Netmiko device type mặc định |

## Chạy

```bash
python3 main.py
```

Kết quả in ra console:

```
[CHANGED] Villa 12 (10.8.10.130)
[UNCHANGED] Villa 01 (10.8.10.119)
...
========== BACKUP SUMMARY ==========
Total switches : 72
Changed        : 1
Unchanged      : 70
Failed         : 1
Duration       : 412.3 seconds
====================================
```

### Chạy định kỳ (cron)

```cron
# Backup mỗi ngày 01:30
30 1 * * * cd /opt/ruckus-villa-backup && /usr/bin/python3 main.py >> logs/cron.log 2>&1
```

## Khôi phục cấu hình (restore)

1. Mở file mới nhất trong `paste_ready/` tương ứng với switch.
2. Đăng nhập switch, vào `enable` → `configure terminal`.
3. Dán toàn bộ nội dung file (đã có sẵn `configure terminal` … `end`).
4. Lưu cấu hình: `write memory`.
5. Chạy lại `main.py` để hash trong state khớp với cấu hình mới.

## Xử lý sự cố

| Hiện tượng | Cách xử lý |
|---|---|
| `Initialization failed` | Kiểm tra `connections.yaml` (đúng cú pháp YAML, có `name` + `ip`). |
| `Failed` hàng loạt | Kiểm tra route/VLAN tới dải `10.8.10.0/24`, Telnet/SSH còn bật, tài khoản đúng. |
| Không thấy backup mới | Cấu hình không đổi → trạng thái `UNCHANGED` (đúng thiết kế). |
| Muốn backup lại toàn bộ | Xoá `state/backup_state.json` rồi chạy lại (script sẽ bootstrap lại từ thư mục `backup/`). |
| Log không ghi | Thư mục `logs/` phải ghi được; kiểm tra quyền. |
