# SafelockRepo

Official APT Repository for SafeLock iOS Tweak — dùng được với **Sileo, Zebra, Installer, Cydia**.

Mỗi lần push lên `main`, GitHub Actions tự build lại toàn bộ repo (Packages, Release, depiction Sileo, banner, trang web) và deploy lên GitHub Pages.

## Thêm repo vào Sileo

```
https://hoangnhatkhang24062.github.io/SafelockRepo/
```

## Cấu trúc

```
├── debs/                  ← bỏ file .deb vào đây
├── meta/<package-id>.json ← mô tả, banner, screenshot, changelog (tuỳ chọn)
├── assets/                ← icon / banner riêng (tuỳ chọn)
├── screenshots/           ← ảnh chụp màn hình tweak (tuỳ chọn)
├── repo.json              ← tên repo, màu chủ đạo, link
├── web/                   ← CSS/JS của trang web
├── scripts/build.py       ← script build
└── .github/workflows/build.yml
```

## Setup một lần

1. **Settings → Pages → Build and deployment → Source: `GitHub Actions`**
2. Push toàn bộ nội dung repo này lên nhánh `main`.
3. Vào tab **Actions**, đợi workflow xanh. Repo chạy tại link ở trên.

## Cập nhật tweak (tự động)

1. Upload file `.deb` mới vào `debs/` (tên dạng `com.xxx.yyy_1.0.1_iphoneos-arm.deb`).
2. Commit → Actions tự chạy → repo cập nhật sau ~1 phút.

Hoặc đính file `.deb` vào một **GitHub Release**, rồi vào Actions → *Build & Deploy APT repo* → **Run workflow**.

Giữ lại các bản `.deb` cũ trong `debs/` nếu muốn người dùng downgrade được.

## Tuỳ biến giao diện (kiểu Havoc)

- Tên, mô tả, màu chủ đạo: sửa `repo.json` (`accent` = mã màu hex).
- Trang riêng cho từng tweak: tạo `meta/<package-id>.json` (xem file mẫu `meta/com.hoangnhatkhang.safelock.json`). **Tên file phải trùng đúng `Package:` trong file deb.**
  - `tagline`, `description` (Markdown), `changelog`, `screenshots`, `links`, `requires`, `tint`
  - `icon` / `banner`: đường dẫn ảnh trong repo (vd `assets/safelock/icon.png`). Bỏ trống thì script tự vẽ icon + banner.
- Icon repo: đặt `assets/CydiaIcon.png` (120×120). Bỏ trống thì tự sinh.
- Banner nổi bật trên trang chủ Sileo: lấy từ `banner` của từng package (`"featured": false` để ẩn).
- Domain riêng: tạo file `CNAME` ở thư mục gốc chứa domain.

## Chạy thử trên máy

```bash
pip install pillow
python scripts/build.py          # output ở _site/
cd _site && python -m http.server 8000
```
