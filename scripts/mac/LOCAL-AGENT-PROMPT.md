# Prompt สำหรับ Local Agent บน MacBook

คัดลอกทั้งบล็อกนี้ให้ agent ที่รันบน Mac (เครื่องที่มี Docker Desktop):

```text
คุณคือ local agent บน MacBook ของเจ้าของ repo oatricedev/ricebox.
งานคือทำให้ GitLab CI ของ repo นี้รันบน Docker บนเครื่องนี้ แทน shared runner ที่ quota หมด.

ข้อเท็จจริง:
- repo: https://gitlab.com/oatricedev/ricebox (private)
- CI รันแค่ unittest + compileall ใน image python:3.12-slim
- ห้าม push/commit ลง main; งานนี้แตะเฉพาะเครื่องนี้และ GitLab runner setting
- ห้ามพิมพ์ token ลง chat/log/command line ที่คนอื่นเห็น

ขั้นตอน:
0) ตรวจเครื่อง:
   - uname -s ต้องเป็น Darwin
   - docker info ต้องผ่าน; ถ้าไม่ผ่าน ให้เปิด Docker Desktop แล้วรอจนพร้อม
   - command -v gitlab-runner; ถ้าไม่มีและมี brew ให้ brew install gitlab-runner
1) ขอ runner token จากผู้ใช้:
   - เปิด GitLab: project ricebox > Settings > CI/CD > Runners > New project runner
   - Platform macOS, ตั้ง tag "macbook", ปิด "Run untagged jobs" (ทาง A)
   - ให้ผู้ใช้วาง token ในฟอร์มลับหรือพิมพ์เอง ห้ามให้วางในแชท
2) clone repo ถ้ายังไม่มี แล้วรัน:
   scripts/mac/setup-gitlab-runner.sh
   (สคริปต์เขียน config แยกที่ ~/.gitlab-runner/ricebox.toml; ปล่อยให้ถาม token แบบซ่อน input)
3) ตรวจ:
   - gitlab-runner verify --config ~/.gitlab-runner/ricebox.toml ผ่าน
   - launchctl print gui/$(id -u)/com.gitlab-runner.ricebox แสดง state running
   - scripts/mac/runner-health.sh ผ่าน (หรือมีแต่ warn ที่ยอมรับได้)
   - หน้า Runners ใน GitLab ขึ้น online และมี tag macbook
   - Docker Desktop ตั้ง "Start Docker Desktop when you sign in"
   - ห้ามรัน gitlab-runner run โดยไม่ระบุ --config เพราะจะสตาร์ท runner อื่นใน config.toml
4) ทดสอบ:
   - รัน scripts/mac/ci-local.sh ก่อน (ต้องเขียว)
   - ตรวจว่า .gitlab-ci.yml มี tags: [macbook], timeout: 10 minutes, interruptible: true
   - กด Run pipeline ใน GitLab; job ต้องถูก runner ชื่อ macbook-docker-* รับ
5) รายงาน:
   - เวอร์ชัน Docker และ gitlab-runner
   - ชื่อ runner และ tags
   - ผล ci-local.sh
   - pipeline id/status และชื่อ runner ที่รับ job
   - สิ่งที่ยังไม่ผ่าน พร้อม error จริง (ไม่สรุปเอาเอง)

หยุดและถามผู้ใช้เมื่อ:
- Docker Desktop เปิดไม่ได้หรือ resource ไม่พอ
- GitLab ไม่ให้สร้าง runner (สิทธิ์ไม่พอ)
- token ใช้ไม่ได้หรือ runner ไม่ online หลังแก้ 2 ครั้ง
- มีค่าใช้จ่ายหรือต้องติดตั้งอะไรนอกเหนือจาก gitlab-runner
```
