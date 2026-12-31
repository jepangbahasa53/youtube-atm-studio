---
title: YouTube ATM Studio
emoji: 🎬
colorFrom: red
colorTo: gray
sdk: docker
app_port: 7860
---

# YouTube ATM & Agen Auto-Benahi Studio

Web dashboard YouTube ATM (Amati, Tiru, Modifikasi) dengan Multi-Key Gemini Auto-Failover, yt-dlp scraper, Policy Guard, Feed Previewer, dan Chat Agen AI.

## Secret yang harus diisi di hosting

- `GEMINI_API_KEYS` — satu atau beberapa Gemini API key, pisahkan koma.
- `APP_ACCESS_TOKEN` — kata sandi bebas buatanmu. Bila diisi, semua `/api/` meminta token ini; dashboard akan menanyakannya sekali lalu menyimpannya di browser. Wajib bila Space bisa diakses orang lain, supaya kuota Gemini-mu tidak dipakai orang.

Catatan: angka dashboard dan daftar video di halaman adalah data contoh, belum terhubung ke channel YouTube. Key yang ditambah lewat panel hanya hidup di memori sampai server restart. Membuat Docker Space di Hugging Face saat ini butuh paket berbayar (PRO untuk akun pribadi).


## Cara jalan gratis tanpa Hugging Face PRO (Render)

1. Buat repo GitHub baru (boleh Private), upload semua file di folder ini ke root repo.
2. Di render.com: New > Blueprint, hubungkan repo itu. Render membaca `render.yaml` (Docker, plan free, health check `/healthz`).
3. Saat diminta environment variable, isi `GEMINI_API_KEYS` dan `APP_ACCESS_TOKEN` (kata sandi buatanmu). Jangan tulis key di file/repo.
4. Deploy. Link jadinya `https://youtube-atm-studio.onrender.com` atau nama lain bila sudah dipakai orang.
5. Buka link, masukkan `APP_ACCESS_TOKEN` saat dashboard meminta.

Port mengikuti `$PORT` dari hosting, bawaan 7860, jadi paket yang sama tetap jalan di Hugging Face Docker (PRO) maupun Render. Layanan gratis Render tidur setelah 15 menit tanpa pengunjung dan bangun lagi saat dibuka, jadi bukaan pertama bisa menunggu sekitar semenit.
