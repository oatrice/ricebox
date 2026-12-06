# CI บน MacBook ด้วย Docker (self-hosted runner)

## ทำไมต้องย้าย

GitLab shared runner ของบัญชีนี้ตอบ `ci_quota_exceeded` ทุก job (pipeline 3158015911, 3158016809, 3158020727) เพราะ minutes หมด — ไม่ใช่โค้ดพัง

ทางแก้คือให้เครื่อง Mac ของคุณเป็น **project runner** ของ `oatricedev/ricebox` แล้วให้ job วิ่งใน Docker บนเครื่องนั้น ไม่กิน shared minutes

## สิ่งที่ job ทำ

`.gitlab-ci.yml` รันแค่:

```sh
python3 -m unittest discover -s tests -v
python3 -m compileall -q google_multi bin
```

ใน image `python:3.12-slim` ใช้เวลาประมาณไม่ถึง 2 นาทีหลัง image พร้อม ไม่มีการอ่านอีเมล ไม่ใช้ credential ของ ricebox และไม่แตะข้อมูลส่วนตัว

## วิธีที่ 1: ตรวจโค้ดบน Mac ทันที (ไม่ต้องมี GitLab runner)

```sh
git clone https://gitlab.com/oatricedev/ricebox.git
cd ricebox
scripts/mac/ci-local.sh
```

สคริปต์ใช้ `--pull=always` และ `--network none` — ดึง image ใหม่ทุกครั้ง และปิด network เพราะชุดเทสต์เป็น offline

ถ้า Docker Desktop ยังไม่รัน สคริปต์จะหยุดและบอกให้เปิดก่อน

## วิธีที่ 2: ให้ GitLab pipeline วิ่งบน Mac (runner)

### 1) สร้าง runner ใน GitLab

Project `oatricedev/ricebox` → **Settings → CI/CD → Runners → New project runner**

- Platform: **macOS**
- Tags: `macbook`
- **Run untagged jobs: ปิด** (ใช้ทาง A)
- Create → คัดลอก token ที่ขึ้นครั้งเดียว (`glrt-...`)

> token เป็นความลับ เก็บเฉพาะบน Mac อย่าวางในแชท git หรือ issue และอย่าใส่ใน command line ที่ลง shell history

### 2) ติดตั้งและลงทะเบียนบน Mac

```sh
cd ricebox
scripts/mac/setup-gitlab-runner.sh
# วาง token ตอนถูกถาม (ซ่อน input)
```

สคริปต์จะ:

1. ตรวจ Docker Desktop กำลังรัน
2. ติดตั้ง `gitlab-runner` ผ่าน Homebrew ถ้ายังไม่มี
3. ลงทะเบียนแบบ Docker executor ด้วย image `python:3.12-slim` และ `--docker-pull-policy always`
4. สร้าง LaunchAgent `com.gitlab-runner.ricebox` ให้เริ่มเองตอน login (umask 077, log mode 600)
5. ตรวจ launchd state และ `gitlab-runner verify`

ไม่ต้องใช้ `sudo`; config อยู่ที่ `~/.gitlab-runner/config.toml` mode `600`

### 3) เลือกให้ job มาที่ Mac

**A. ใช้ tag (แนะนำ)** — job มี `tags: [macbook]` และ runner มี tag เดียวกัน

เพิ่มใน `.gitlab-ci.yml` ใต้ `test:`:

```yaml
  tags:
    - macbook
  timeout: 10 minutes
  interruptible: true
```

- shared runner ไม่มี tag นี้ จึงแย่ง job ไม่ได้ แม้ minutes จะกลับมา
- ถ้า Mac หลับ job จะค้าง `pending` (ไม่ fail) — ตั้ง project pending timeout ให้ fail ภายในไม่กี่ชั่วโมงถ้าไม่ต้องการรอ
- ไม่ต้องปิด shared runners ของโปรเจกต์

**B. ไม่แก้โค้ด** — เปิด **Run untagged jobs** ตอนสร้าง runner แล้วปิด **shared runners** ของโปรเจกต์

- ใช้ได้ แต่ต้องจำว่าห้ามเปิด shared runners กลับมา ไม่งั้น job จะกลับไปกิน quota
- ถ้ามี runner untagged อื่นในอนาคต job อาจไปที่นั้น

### 4) ตรวจว่าใช้ได้

- หน้า Runners ขึ้น **online** สีเขียว
- `launchctl print gui/$(id -u)/com.gitlab-runner.ricebox` แสดง `state = running`
- กด **Run pipeline** บน `main` หรือ push commit ใหม่
- job `test` ต้องมี runner description ขึ้นต้นด้วย `macbook-docker-`

ถ้า job ยัง `pending`: ตรวจว่า runner online, Docker รันอยู่, และ tag ตรงกับ `macbook`

## ข้อจำกัดที่ต้องรู้

- **Mac ต้องตื่นและออนไลน์** ตอน pipeline วิ่ง; เครื่องหลับ = job ค้าง
- Docker Desktop ต้องรันอยู่; เปิด “Start Docker Desktop when you sign in”
- runner นี้รันโค้ดจาก repo ใน container บนเครื่องคุณ — ใช้กับ repo ที่เชื่อถือได้เท่านั้น (Docker ช่วยจำกัด แต่ไม่ใช่ sandbox สำหรับโค้ดอันตราย)
- ไม่ควรตั้ง `concurrent` เกิน 1 บนแล็ปท็อป (ค่า default คือ 1)
- token ของ runner ใช้สั่ง job ได้ ถ้าหลุดให้ revoke ใน GitLab แล้วสร้างใหม่
- log ของ runner ไม่ rotate เอง; ถ้าโตให้ truncate หรือตั้ง newsyslog

## หยุด/ถอน

```sh
launchctl bootout gui/$(id -u)/com.gitlab-runner.ricebox
rm ~/Library/LaunchAgents/com.gitlab-runner.ricebox.plist
```

แล้วลบ runner ใน GitLab (Settings → CI/CD → Runners)

## ทางเลือกสำรอง

ถ้าไม่อยากเปิดเครื่องทิ้งไว้: เติม CI minutes ใน GitLab, หรือใช้ runner เครื่องอื่น (Linux/NAS) ที่ออนไลน์ตลอด — เปลี่ยน launchd เป็น systemd และใช้สคริปต์เดียวกันได้
