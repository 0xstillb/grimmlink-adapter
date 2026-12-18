# GrimmLink Adapter · ภาษาไทย

[🇬🇧 English](README.en.md) · [🇹🇭 ภาษาไทย](README.th.md) · [← หน้าหลักโครงการ](README.md)

## ✨ Adapter ทำอะไร

### การซิงก์ในรุ่นที่กำลังพัฒนา

Adapter ใช้ผลตรวจสิทธิ์ร่วมกันภายในคำขอเดียว เมื่อสถานะหนังสือเป็น `READING` อยู่แล้ว การส่งตำแหน่งผ่าน Book API จะข้ามการอ่านสถานะซ้ำ สำหรับเล่มที่ยังไม่เริ่มอ่าน ระบบยังตรวจสถานะก่อนเปลี่ยนและอ่านกลับหลังบันทึก

เครื่องที่จับคู่แล้วใช้ช่องทางเดิมเพื่อดึง Metadata โดยระบุ `bookId` หรือ `bookHash` ส่วน `bookFileId` ใช้แยกไฟล์ของหนังสือเล่มเดียวกัน เมื่อส่งข้อมูลแล้วได้ HTTP 202 ให้ตรวจผลด้วยเลขรับงานจนสำเร็จ รายละเอียดอยู่ใน[เช็กลิสต์ก่อนออกรุ่น](docs/RELEASE_CHECKLIST.md)

### Adapter 1.0.0 และ Plugin 4.0.0

อัปเกรด Adapter ก่อน สำรองฐานข้อมูล SQLite กุญแจเข้ารหัส และค่าตั้ง KOReader ไว้ ย้ายโฟลเดอร์ปลั๊กอินเดิมไปเก็บนอกโฟลเดอร์ plugins แล้วแตก ZIP ใหม่ลงใน plugins และเปิด KOReader ใหม่ โหมดจับคู่รุ่น 4.0 ต้องใช้ Adapter 1.0 ส่วน KOSync Login เดิมยังใช้ได้

- **Auto** ตรวจคำตอบที่มีลายเซ็นจาก Adapter โดยไม่ต้องอ่านชื่อ Wi-Fi หรือขอสิทธิ์ตำแหน่ง ถ้าเป็น HTTP และ IPv4 ตัวเลขทั้งคู่ จะลองพร้อมกันแล้วใช้ฝั่งแรกที่ยืนยันได้ ถ้าใช้ชื่อโฮสต์หรือ HTTPS จะตรวจตามลำดับ
- ตั้ง `READER_LAN_URL` และ `READER_TAILSCALE_URL` ใน Adapter เพื่อเสนอที่อยู่ตอนจับคู่ หรือกำหนด **Remote URL** เองบนเครื่องอ่าน ยืนยันเฉพาะที่อยู่ของ Adapter ตัวเดียวกัน ลายเซ็นใช้ตรวจคำตอบขณะเลือกเส้นทาง ข้อมูลบน HTTP ยังไม่เข้ารหัส ให้ใช้เฉพาะเครือข่ายส่วนตัวที่ไว้ใจได้หรือใช้ HTTPS
- **Sync Shelves** ตรวจรุ่นของทุกชั้นในครั้งเดียว ถ้าตรงกันและแคชอายุไม่เกิน 3 นาที จะข้ามการตรวจไฟล์ซ้ำได้ไม่เกิน 24 ชั่วโมง กด **Force Full Sync** เมื่อต้องการข้อมูลสด หากตั้งซิงค์อัตโนมัติตอนปลุกเครื่อง ระบบจะพักการโหลดเมื่อเครื่องรายงานแบตเตอรี่ไม่เกิน 15% และไม่ได้ชาร์จอยู่
- **Retry Failed Downloads** ดาวน์โหลดต่อจากส่วนที่มีบนเครื่องและตรวจ SHA-256 ทั้งเล่มก่อนรับไฟล์ Adapter ยังต้องอ่านไฟล์เดิมจาก Grimmory ตั้งแต่ต้น ควรเผื่อพื้นที่ชั่วคราวสำหรับอีกหนึ่งสำเนา
- **Sync Center → Library Repair** ตรวจไฟล์หาย ไฟล์ที่เปลี่ยน ขนาดแต่ละชั้น และจำนวนไฟล์ที่มีเนื้อหาซ้ำกัน กดยืนยันเพื่อดาวน์โหลดสำเนาใหม่เฉพาะรายการที่มีปัญหา ไฟล์ที่โหลดด้วยรุ่นเก่าอาจไม่มีค่า SHA-256 สำหรับเทียบ
- **Book Updates** ตรวจจากรหัสไฟล์หลัก ขนาด และค่าแฮชหรือเวลาแก้ไขเมื่อมีข้อมูล การเปลี่ยนเนื้อหาที่ขนาดเท่าเดิมอาจตรวจไม่พบหากเซิร์ฟเวอร์ไม่ส่งข้อมูลเหล่านี้ หนังสือเดิมจะถูกเก็บไว้เสมอ
- สำหรับ EPUB ที่ปลั๊กอินมีประวัติไฟล์ทั้งสองรุ่น ให้ปิดหนังสือและเลือก **Copy reading data** ก่อนเปิดเล่มใหม่ ระบบจะคัดลอกตำแหน่งกับบันทึกเมื่อข้อความและ CFI ของทุกตำแหน่งตรงกันและเล่มใหม่ยังไม่มีค่าการอ่าน ใช้ **Restore original** เพื่อกลับไปใช้ไฟล์เดิมโดยเก็บทั้งสองเล่ม
- หน้า **อุปกรณ์** แสดงจำนวนชั้นที่เครื่องตรวจล่าสุดและสถานะคิว **Sync Pending** ใช้เลขรับงานเพื่อตรวจผลหลัง Grimmory ยืนยัน

#### การจับคู่

1. เปิด `/api/grimmlink/v2/local/metadata` บน Adapter เชื่อมบัญชีงานเบื้องหลังครั้งเดียว ไปหน้า **เครื่องอ่าน** แล้วกด **สร้างรหัสจับคู่** ถ้ามีบัญชีที่ผูกไว้เพียงบัญชีเดียว หน้าเว็บใช้บัญชีนั้นได้ทันที หากมีหลายบัญชีและเว็บเข้าระบบอัตโนมัติ จะขอยืนยันบัญชีเมื่อจัดการอุปกรณ์

   เมื่อมีบัญชีที่ผูกไว้เพียงบัญชีเดียว ผู้ที่เข้าถึงหน้า Adapter ในเครือข่ายสามารถสร้างรหัสจับคู่และเพิกถอนเครื่องได้ ควรจำกัดการเข้าถึง Adapter ให้เฉพาะเครือข่ายส่วนตัวที่ไว้ใจได้
2. บน KOReader เปิด **GrimmLink → Settings → Connection → Pair Device** ใส่ที่อยู่ Adapter แล้วกรอกรหัส 6 หลักภายใน 5 นาที ถ้าใส่แค่ IPv4 ระบบจะใช้ HTTP พอร์ต 8085 แนะนำ HTTPS และใช้ HTTP เฉพาะบน LAN ส่วนตัวหรือ Tailscale ที่ไว้ใจได้
3. ตรวจชั้นที่เลือกใน **My Shelves** เมื่อเปลี่ยนบัญชี แล้วกด **Test Connection** เพื่อดูเวลาเชื่อมต่อ Adapter และสถานะ Grimmory ที่ตรวจล่าสุดแยกกัน หากใช้ **Auto** ให้ยืนยัน Remote URL เฉพาะที่อยู่ของ Adapter ตัวเดียวกัน

หลังจับคู่แล้ว Adapter ตอบได้แม้ Grimmory ออฟไลน์ เมื่อใช้ข้อมูลจากแคชจะมีป้ายกำกับที่ชั้นหนังสือและ Continue Reading กด **Force Full Sync** เพื่อดึงชั้นล่าสุด ไฟล์หนังสือยังโหลดทีละเล่มผ่าน Shelf Sync การยืนยันลบไฟล์และแก้ตำแหน่งอ่านที่ขัดกันต้องใช้ข้อมูลสด

Adapter เก็บตำแหน่งอ่าน คะแนน ที่คั่นหน้า และไฮไลต์ที่รอส่ง แล้วลองใหม่อัตโนมัติ กด **Sync Pending** เพื่อตรวจผลหรือส่งงานที่ยังค้างในเครื่อง สถานะเข้าคิวหมายถึงยังรอ Grimmory ยืนยัน เก็บไฟล์ตั้งค่าเครื่องอ่านไว้เป็นส่วนตัว การเพิกถอนเครื่องในหน้าอุปกรณ์จะยกเลิกคิวบน Adapter ของเครื่องนั้นด้วย

โหมดจับคู่ใช้ Book API ของ Grimmory และต้องใช้ตัวแปลงตำแหน่งสำหรับ EPUB หากต้องการให้ตำแหน่งส่งต่อเข้า KOSync โดยตรง ให้ใช้ **KOSync Login** เดิม

### Shelf Sync

Adapter **0.5.0** และ Plugin **3.4** เลือกชั้นปกติและ Magic Shelf ได้หลายชั้นใน **My Shelves** กด **Save** เพื่อบันทึกโดยยังไม่เริ่มดาวน์โหลด จากนั้นเปิด **Preview Changes** เพื่อตรวจรายการรวม หรือใช้ **Sync Shelves** เพื่อดาวน์โหลดทีละเล่ม หนังสือซ้ำหลายชั้นจะโหลดครั้งเดียว

- **Delta Sync** ลดข้อมูลที่ส่งจาก Adapter ไปยังเครื่องอ่านหลังซิงก์สำเร็จครั้งแรก โดย Adapter ยังอ่านทั้งชั้นจาก Grimmory เพื่อเทียบรายการ เมื่อต้องการตรวจใหม่ใช้ **Settings → Shelf Sync → Force Full Sync**
- **Magic Shelf** อ่านอย่างเดียว หากเข้าถึงไม่ได้จะพักชั้นนั้นและงดล้างไฟล์ ชั้นปกติยังซิงก์ได้
- ค่าเริ่มต้นเก็บไฟล์ในเครื่อง หากเปิดลบสองทาง ให้ตรวจรายการแล้วกด **Verify and Sync** ระบบจะตรวจชั้นอีกครั้งก่อนลบเฉพาะสำเนาที่จัดการเองและไม่มีชั้นอื่นใช้อยู่ ดูรายการที่ติดปัญหาที่ **Sync Center → View Issues**

Adapter **0.4.0** และ Plugin **3.3** เพิ่ม **GrimmLink → Continue Reading** ดูหนังสือที่กำลังอ่านหรืออ่านซ้ำจาก Grimmory ได้สูงสุด 20 เล่ม เรียงตามเวลาอ่านล่าสุด ใช้เมนูนี้ได้ทั้งจาก Sync Center และปุ่มลัด KOReader หรือ SimpleUI

- เมื่อเลือกหนังสือ Plugin จะเทียบแฮชของไฟล์ในเครื่องกับไฟล์หลักบนเซิร์ฟเวอร์ การตรวจครั้งแรกต้องเปิดใช้การค้นหาแฮชแบบอ่านอย่างเดียวใน Adapter หลังตรวจแล้วสามารถเปิดไฟล์เดิมจากรายการที่บันทึกไว้ขณะออฟไลน์ได้
- ถ้าไม่มีไฟล์ ให้เลือก **Check Shelf Sync** หากเล่มนั้นยังไม่อยู่ในชั้นปกติที่เลือก กด **Add to Shelf** เพื่อเพิ่มบน Grimmory ทันที จากนั้นตรวจรายการทั้งชั้นและกด **Verify and Sync** เมื่อต้องการซิงก์ การยกเลิกในหน้า Preview จะคงเล่มที่เพิ่มไว้บนชั้น
- การเปิดรายการอ่านต่อไม่ดาวน์โหลดหนังสือ ไฟล์ยังดาวน์โหลดทีละเล่มผ่าน Shelf Sync ตามเดิม

Adapter **0.3.0** และ Plugin **3.2** เพิ่ม **GrimmLink → Sync Center** สำหรับดูคิวและตรวจรายการเปลี่ยนแปลงของชั้นปกติก่อนซิงก์ เมื่อเปิดหนังสือ เลือก **Progress History** เพื่อย้อนตำแหน่งในเครื่องได้แม้ออฟไลน์ หรือกด **Load Adapter History** เพื่อดูตำแหน่งที่ส่งสำเร็จสูงสุด 25 รายการต่อเล่มของบัญชีนี้

เปิดแท็บ **อุปกรณ์** ที่ `/api/grimmlink/v2/local/metadata#devices` เพื่อดูผลการส่งตำแหน่งครั้งล่าสุดและเวลาที่สำเร็จล่าสุด สูงสุด 32 เครื่องต่อบัญชี เริ่มเก็บหลังอัปเกรดฐานข้อมูลเป็นรุ่น 016 เครื่องที่หยุดส่งข้อมูลแล้วอาจยังปรากฏในรายการ

Adapter **0.2.0** ทำงานร่วมกับ Plugin **3.1** เพื่ออ่านรายการหนังสือทั้งชั้นครั้งเดียวต่อรอบปกติและตรวจตำแหน่งอีกครั้งก่อนส่งจุดที่ผู้ใช้เลือก หากพบข้อมูลขัดกัน ให้เปิดเล่มนั้นแล้วเลือก **Sync Reading Progress** ส่วนรายการดาวน์โหลดที่ล้มเหลวให้กด **Retry Failed Downloads** ในหน้าสรุปหรือใน **Shelf Sync Settings** ไคลเอนต์เดิมยังใช้ API รายการแบบเดิมได้

GrimmLink Adapter เชื่อม KOReader และ Readest เข้ากับ **Grimmory แบบ stock ที่ไม่แก้ไขตัว server** ทำหน้าที่แปลงคำขอจาก reader, sync ข้อมูลการอ่าน และให้หน้าเว็บส่วนตัวสำหรับตั้งค่า Metadata กับตรวจสอบระบบ

- 📚 Sync shelf, progress, read status, bookmark, highlight, rating และ reading session ตามความสามารถของ reader/plugin ที่ตั้งค่าไว้
- 🔐 Reader ใช้บัญชี/ข้อมูลรับรอง KOReader หรือ Grimmory ของตัวเอง ส่วนหน้า Metadata เชื่อมบัญชี Grimmory สำหรับงานเบื้องหลังครั้งแรก
- 🗃️ Cache, credential, retry state และข้อมูล sync ของ Adapter เก็บใน SQLite ของ Adapter เอง
- 🧭 ใช้ OPF และ JSON sidecar เป็นแหล่ง metadata ได้ ตัวอย่าง Compose สำหรับ Pi เขียนผ่าน Grimmory API และ mount โฟลเดอร์หนังสือแบบ read-only
- 🚫 Adapter ไม่แทนที่ Grimmory, ไม่เขียน MariaDB ของ Grimmory โดยตรง และไม่ต้องเปิด port สู่อินเทอร์เน็ตสาธารณะ

## 🚀 เลือกวิธีใช้งาน

| วิธี | เหมาะกับ | URL สำหรับ reader |
| --- | --- | --- |
| รัน Python ในเครื่อง | ทดลองบน Windows/macOS/Linux หรือใช้จากเครื่องเดียวกัน | `http://localhost:8085` |
| Docker บน Raspberry Pi | เปิดตลอดเพื่อ sync ในบ้านหรือผ่าน Tailscale | `http://<Pi-IP>:8085` |

> **เรื่อง localhost:** `localhost` หมายถึงเครื่องที่กำลังเปิดแอปอยู่เสมอ Reader อีกเครื่องจะใช้ `localhost` เพื่อเรียก Adapter บน PC หรือ Pi ไม่ได้ ต้องใช้ IP ของเครื่องนั้นแทน

## 🖥️ รันในเครื่อง Windows/macOS/Linux

### ต้องมีอะไรบ้าง

- Python 3.12 ขึ้นไป
- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- Grimmory ที่เครื่องนี้เรียกถึงได้ (ค่าเริ่มต้น `http://localhost:6060`)

### ติดตั้งและเปิดใช้งาน

```bash
git clone https://github.com/0xstillb/grimmlink-adapter.git
cd grimmlink-adapter
uv sync
```

สร้างไฟล์ `.env` จาก template:

```powershell
# Windows PowerShell
Copy-Item .env.example .env
```

```bash
# macOS / Linux
cp .env.example .env
```

แก้ `.env` อย่างน้อยให้มีค่านี้:

```dotenv
GRIMMORY_BASE_URL=http://localhost:6060
ADAPTER_HOST=0.0.0.0
ADAPTER_PORT=8085
GRIMMORY_DB_ENABLED=false
```

จากนั้นเริ่ม Adapter:

```bash
uv run python -m grimmlink_adapter.main
```

เปิด **[http://localhost:8085](http://localhost:8085)** หน้าแรกจะพาไปหน้า Metadata ที่ `/api/grimmlink/v2/local/metadata`

### ใช้จากอุปกรณ์อีกเครื่อง

ดู LAN IP ของ PC แล้วตั้ง URL ใน reader เป็น `http://<PC-LAN-IP>:8085` อนุญาต TCP port `8085` ใน firewall เฉพาะ private LAN หากอยู่นอกบ้านให้เชื่อม Tailscale แล้วใช้ Tailscale IP ของ PC อย่าทำ port forwarding `8085` จาก router

ถ้า Grimmory ไม่ได้รันในเครื่องเดียวกัน ให้ตั้ง `GRIMMORY_BASE_URL` เป็น URL ที่ **process ของ Adapter เรียกถึงได้** เช่น IP ของ Grimmory แทน `localhost` ถ้า Adapter อยู่ใน Docker, `localhost` จะหมายถึง container ของ Adapter เอง ให้ใช้ชื่อ service ของ Grimmory บน Docker network เดียวกัน หรือ address ของ host ที่ container เรียกถึงได้

## 🍓 ติดตั้งใหม่บน Raspberry Pi

วิธีนี้ติดตั้ง **เฉพาะ Adapter** โดยสมมติว่ามี Grimmory, MariaDB, Docker Compose และ mount NAS อยู่บน Pi แล้ว แนะนำ host ที่ใช้ Raspberry Pi OS/Docker แบบ 64-bit

### 1. สร้างโฟลเดอร์และ volume เก็บข้อมูล

```bash
sudo mkdir -p /opt/grimmlink-adapter
cd /opt/grimmlink-adapter
sudo curl -fsSL https://raw.githubusercontent.com/0xstillb/grimmlink-adapter/main/deploy/pi-compose.yml -o compose.yml
sudo docker volume create grimmlink_adapter_data
```

Named volume นี้เก็บสถานะของ Adapter ให้คงอยู่เมื่อลบหรืออัปเดต container

### 2. สร้างไฟล์ `.env` ส่วนตัว

```bash
sudo nano .env
```

ใส่ค่าเหล่านี้ แล้วเปลี่ยนตัวอย่างเป็นค่าจริง:

```dotenv
GRIMMLINK_ADAPTER_IMAGE=ghcr.io/0xstillb/grimmlink-adapter:latest
LAN_IP=192.168.1.50
NAS_ROOT=/mnt/nas/books
GRIMMORY_DB_HOST=172.18.0.2
GRIMMORY_DB_USER=grimmlink_readonly
GRIMMORY_DB_PASSWORD=replace-with-a-strong-password
GRIMMORY_DB_NAME=grimmory
GRIMMORY_DB_PORT=3306
```

- `LAN_IP`: จอง IP ของ Pi ให้คงที่ใน router
- Compose บน Pi จะ listen ที่ `0.0.0.0` เพื่อให้เรียกได้ทั้งจาก LAN และ Tailscale ให้จำกัด TCP `8085` ใน firewall ของ Pi เฉพาะ network ที่ไว้ใจ และอย่าทำ port forwarding จาก router
- `NAS_ROOT`: **path บน host ของ Pi** ที่ Grimmory ใช้อ่านหนังสือได้ Adapter จะ mount path นี้เป็น `/imports` แบบ read-only
- `GRIMMORY_DB_HOST`: address ของ MariaDB ที่ container แบบ host-network ของ Pi เรียกถึงได้ ซึ่งอาจไม่ใช่ URL ของ Grimmory API ถ้าไม่แน่ใจ ให้ตรวจ container/network ของ MariaDB บน Pi และใช้ address ที่เชื่อมต่อด้วยบัญชี read-only ได้
- `GRIMMORY_DB_USER` / `PASSWORD`: ใช้บัญชี MariaDB แยกที่มีสิทธิ์ **SELECT เท่านั้น** ห้ามใช้บัญชี admin ของ Grimmory
- `GRIMMLINK_ADAPTER_IMAGE`: image ที่จะใช้จาก GHCR ค่าเริ่มต้น `latest` จะถูก publish เมื่อ build ของ `main` หรือ version release ผ่าน validation แล้ว หากต้องการ pin เวอร์ชัน ให้เปลี่ยน `latest` เป็น version/commit tag แบบระบุแน่นอน

การค้นหา hash ของหนังสือบางเล่มครั้งแรกบน Grimmory stock ต้องใช้ DB lookup นี้ ซึ่งเป็นแบบอ่านอย่างเดียว เก็บ `.env` ให้เป็นส่วนตัว:

```bash
sudo chmod 600 .env
```

### 3. เริ่ม Adapter

```bash
sudo docker compose -f compose.yml config
sudo docker compose -f compose.yml pull
sudo docker compose -f compose.yml up -d
```

ตรวจสถานะ:

```bash
sudo docker compose -f compose.yml ps
sudo docker compose -f compose.yml logs --tail=100 grimmlink-adapter
curl -fsS http://127.0.0.1:8085/healthcheck
curl -i http://127.0.0.1:8085/readyz
```

`/healthcheck` ตรวจว่า process Adapter ยังทำงานหรือไม่ ส่วน `/readyz` ตอบ `200` เมื่อเรียก Grimmory ได้ และ `503` ระหว่างที่ Grimmory ยังเริ่มระบบหรือยังติดต่อไม่ได้ ถ้า `/readyz` เป็น `503` ไม่ได้แปลว่าต้อง restart Adapter

### 4. เปิดหน้าเว็บและเชื่อม reader

- เปิดจาก Pi เอง: **[http://localhost:8085](http://localhost:8085)**
- อุปกรณ์ในบ้าน: **`http://<Pi-LAN-IP>:8085`**
- อยู่นอกบ้านและต่อ Tailscale: **`http://<Pi-Tailscale-IP>:8085`**

ใน KOReader และ Readest ให้ใส่ URL ข้างต้นในช่อง GrimmLink/Adapter server URL อย่าใส่ `localhost` บนอุปกรณ์ reader อีกเครื่อง ปิด router port-forwarding ไว้ และใช้ Tailscale สำหรับเชื่อมจากนอกบ้าน

## ⚙️ ตั้งค่าและใช้งานครั้งแรก

### Sync reader

1. เปิดการตั้งค่า GrimmLink/Adapter ใน reader
2. ตั้ง server URL เป็น address ของ Adapter เช่น `http://192.168.1.50:8085`
3. เข้าสู่ระบบด้วยข้อมูลบัญชี KOReader/Grimmory ที่ reader ใช้อยู่ แล้วสั่ง refresh/sync shelf

เลือก IP ที่อุปกรณ์ reader เรียกถึง: `localhost` ใช้ได้เฉพาะเครื่องเดียวกัน, ในบ้านใช้ Pi LAN IP และเมื่อต่อจากนอกบ้านผ่าน Tailscale ให้ใช้ Pi Tailscale IP

### หน้า Metadata

1. เปิด `http://<Adapter-address>:8085/` แล้วเข้าสู่ระบบด้วยบัญชี Grimmory ที่ใช้จัดการ Library
2. ที่ **Setup** เชื่อมบัญชีงานเบื้องหลังครั้งเดียว หลังจากนั้นหน้าเว็บใช้ Metadata-only session อายุสั้นได้
3. ที่ **Diagnostics** กดตรวจระบบ แก้รายการที่ไม่ผ่าน เช่น Grimmory API, database identity lookup, NAS root หรือ mDNS ก่อนพึ่งพา automation
4. ที่ **Metadata** โหลด Library แล้วจับคู่ path ของแต่ละ Grimmory Library กับ NAS root/โฟลเดอร์ที่ mount ไว้ ตัวอย่าง Compose บน Pi ใช้ `/imports`
5. เลือก source/fields ที่ต้องการแล้วบันทึก policy หากต้องการตรวจทีละไฟล์ ให้ Scan → Preview → Apply เพื่อยืนยันการเขียน

เมื่อเปิด Auto ระบบทำงานกับหนังสือใหม่ได้ หนังสือเก่าอาจต้องสั่ง backfill หนึ่งครั้ง Compose สำหรับ Pi เขียน Metadata ผ่าน API เท่านั้นและไม่เขียนลง NAS ที่ mount แบบ read-only ส่วนการเลือก source รองรับ OPF และ JSON sidecar fallback เมื่อ policy ของ Library อนุญาต การเปลี่ยนปกอาจยังค้างเป็น pending หาก Grimmory ไม่มี upload route ที่ปลอดภัยและรองรับ

### Dashboard

เปิด `/api/grimmlink/v2/local/metadata` แล้วเลือก **ภาพรวม** เพื่อดูคลังที่ Grimmory อนุญาตให้เข้าถึงทั้งหมด เลือกชื่อคลังเพื่อดูการตั้งค่าและประวัติ กดช่วงเวลาเพื่อแก้รอบตรวจ หรือกด **ซิงก์ตอนนี้** เพื่อเติม Metadata เฉพาะช่องที่ว่างในคลังนั้น การดาวน์โหลด Shelf และการซิงก์ตำแหน่งอ่านยังเริ่มจากเครื่องอ่าน

กด **SYNC** บนภาพเต็มจอเพื่อเลือกคลังและยืนยันการเติมข้อมูลที่ว่าง หรือกด **คลังหนังสือ** เพื่อข้ามไปยังรายการ กดชื่อสถานะเพื่อดูรายละเอียด ความคืบหน้าแสดงจำนวนเล่มที่ตรวจในรอบนั้น งานสั้น ๆ อาจจบก่อนรอบอัปเดตสถานะถัดไป

ตัวเลขด้านบนเป็นอัตราต่อวินาทีเฉลี่ยในช่วง 10 วินาทีล่าสุด แยกตามบัญชี **SCAN** นับเล่มที่ตรวจและไฟล์ข้อมูลที่พบ มีผลต่อขนาดรูปทรง **SYNC** นับเล่มที่ซิงก์ การตรวจชั้นหนังสือ งานรับส่งและการซิงก์ของเครื่องอ่าน มีผลต่อการเปลี่ยนรูปผิว ส่วน **WRITE** นับการอัปเดต Metadata ที่สำเร็จ มีผลต่อความสว่างและจำนวนอนุภาค ระบบใช้กิจกรรมรวมปรับความเรืองแสง หนังสือหนึ่งเล่มอาจมีผลกับตัวนับทั้งสาม ตัวนับนี้เก็บในหน่วยความจำชั่วคราวเท่านั้น

เลือกภาพโครเมียม อนุภาค หรือโครงเส้นได้ที่มุมล่างขวาของภาพ ใช้ปุ่มปรับภาพเพื่อเปิด **ลดการเคลื่อนไหว** ภาพวาดในเบราว์เซอร์และหยุดเมื่อเลื่อนพ้นจอหรือสลับแท็บ หน้าเว็บไม่ใช้เสียงหรือไมโครโฟน ฟอนต์ทั้งหมดโหลดจาก Adapter

### การตรวจคลังอัตโนมัติ

- เปิด Auto แยกแต่ละคลัง ค่าเริ่มต้นสำหรับคลังที่ตั้งค่าใหม่คือ 15 นาที คลังที่เคยบันทึกไว้จะใช้ค่าเดิม ถ้าเพิ่มหนังสือนาน ๆ ครั้ง เลือก 30 หรือ 60 นาทีได้
- ระบบกระจายรอบที่ตรงกัน เช่น ถ้าเปิด 5 คลังพร้อมกันและตั้งไว้คลังละ 15 นาที รอบแรกจะเริ่มห่างกันประมาณ 3 นาที งานที่กดเองได้คิวก่อน เมื่อเครื่องอ่านรับส่งข้อมูล ระบบจะชะลองานอัตโนมัติ หากกำลังทำงานอยู่จะบันทึกผลเล่มปัจจุบันก่อนพัก
- แต่ละรอบยังอ่านรายชื่อหนังสือจาก Grimmory และตรวจเส้นทาง คุณสมบัติไฟล์ และชื่อไฟล์ประกอบบน NAS หากข้อมูลไม่เปลี่ยนและผลครั้งก่อนเรียบร้อยแล้ว ระบบข้ามการอ่านเนื้อหา OPF/JSON และการขอรายละเอียดรายเล่มได้ พร้อมรวมการบันทึกผลหลายเล่มในครั้งเดียว ระบบจะตรวจซ้ำเมื่อไฟล์หรือการตั้งค่าเปลี่ยน มีงานเขียนที่ยังไม่ยืนยัน หรือผลตรวจเก่าครบ 24 ชั่วโมง
- หลังตรวจครั้งแรก หากไม่พบความเปลี่ยนแปลง ระบบจะเพิ่มช่วงห่างจาก 15 เป็น 30 แล้วเป็น 60 นาที เมื่อตรวจพบความเปลี่ยนแปลงจะกลับมาใช้รอบที่ตั้งไว้ หากตั้งไว้เกิน 60 นาทีจะคงค่านั้นไว้ ไฟล์ใหม่จะถูกตรวจพบเมื่อถึงรอบถัดไป

### ค่าตั้งค่าหลัก

| ตัวแปร | ใช้ทำอะไร | ตัวอย่าง |
| --- | --- | --- |
| `GRIMMORY_BASE_URL` | URL Grimmory ที่ Adapter เรียกได้ | local host: `http://localhost:6060`; Pi host-network: `http://<Pi-LAN-IP>:6060` |
| `ADAPTER_HOST` / `ADAPTER_PORT` | address และ port ที่ Adapter รับการเชื่อมต่อ | `0.0.0.0` / `8085` |
| `GRIMMORY_DB_ENABLED` | เปิด DB lookup แบบอ่านอย่างเดียว | Compose บน Pi ตั้งเป็น `true` |
| `GRIMMORY_DB_HOST`, `USER`, `PASSWORD` | บัญชี MariaDB SELECT-only สำหรับ lookup | เก็บใน `.env` ส่วนตัว |
| `SQLITE_DB_PATH` | ฐานข้อมูล cache/outbox ของ Adapter | local: `data/grimmlink_adapter.db`; Pi: persistent volume |
| `METADATA_IMPORT_ROOTS` | โฟลเดอร์ที่หน้า Metadata ใช้ scan ได้ | local: `[]`; Pi Compose ใช้ `[/imports]` |
| `METADATA_BATCH_SIZE` | จำนวนหนังสือต่อรอบ (1–50 เล่ม) ถ้ามีงานจากเครื่องอ่านพร้อมส่ง โหมด Auto จะจำกัดไว้ไม่เกิน 5 เล่มต่อรอบ | `20` |
| `METADATA_BATCH_SECONDS` | เวลาประมวลผลต่อรอบ (0.25–60 วินาที) เมื่อครบเวลาจะทำเล่มปัจจุบันให้เสร็จและบันทึกผลก่อนส่งต่อคิว | `5` |
| `METADATA_CPU_TARGET_PERCENT` | เป้าหมาย CPU เทียบกับหนึ่งคอร์สำหรับพักงาน Metadata ระหว่างเล่มหรือหน้า (10–100) ไม่จำกัด CPU แบบตายตัว ตั้ง 100 เพื่อปิดการพักตามโหลด | `50` |
| `METADATA_INGESTION_MODE` | วิธีเขียน Metadata | `api_only` เขียนผ่าน Grimmory API |
| `METADATA_FALLBACK` | เปิด/ปิด output-sidecar fallback | `none` ปิดการเขียน output sidecar |
| `MDNS_ENABLED` | ประกาศชื่อ `grimmlink.local` ใน LAN | `true` |

ดูค่าขั้นสูง เช่น timeout, TLS และ Metadata ได้ใน [`.env.example`](.env.example) การแก้ `.env` ต้อง restart process/container ของ Adapter

### กู้คิวของเครื่องที่จับคู่

เมื่อ `readerRecoveryV1` เปิดอยู่ ให้แก้สาเหตุแล้วสั่งซิงก์ด้วยตนเอง Plugin จะลองส่งงานที่ล้มเหลวรายการเดิมอีกครั้ง โดยไม่ส่งทับงานใหม่กว่าของเล่มและประเภทเดียวกัน HTTP 202 หมายถึง Adapter รับคิวแล้ว ให้รอผลจาก Grimmory ก่อนนับว่าสำเร็จ

เมื่อเลือกตำแหน่งอ่านและใช้งานสำเร็จ เครื่องอ่านจะยืนยันเลขรับงานที่ขัดแย้งในรอบซิงก์ตำแหน่งถัดไป Adapter จะเก็บงานที่ยังไม่ได้ทบทวนไว้ การล้างประวัติทำเป็นชุดเล็กทุกชั่วโมง เฉพาะงานที่จบแล้วเกิน 30 วัน ยกเว้นรายการล่าสุดที่ยังต้องใช้ป้องกันงานเก่าถูกส่งซ้ำ

## 🔄 อัปเดตและสำรองข้อมูล

Compose บน Pi ใช้ `latest` เป็นค่าเริ่มต้น และตรวจ image ใหม่จาก registry เมื่อสั่งเริ่ม service หากต้องการดึง image ล่าสุดที่ publish แล้ว ให้รัน:

```bash
sudo docker compose -f compose.yml pull grimmlink-adapter
sudo docker compose -f compose.yml up -d --no-deps grimmlink-adapter
sudo docker compose -f compose.yml ps
```

สำรอง `.env` และ Docker volume `grimmlink_adapter_data` ไปด้วยกัน ใน volume มี SQLite state และ Metadata encryption key หาก key หายอาจต้องเชื่อมบัญชีเบื้องหลัง/บัญชีที่ผูกไว้อีกครั้ง เก็บ backup และ `.env` ให้เป็นส่วนตัว อย่าลบ volume ตอนอัปเดต container

## 🛠️ แก้ปัญหาเบื้องต้น

| อาการ | ตรวจสอบ |
| --- | --- |
| Reader เชื่อมต่อไม่ได้ | URL ต้องเป็น LAN IP ของ Pi/PC และ port `8085`; ตรวจว่า Adapter ทำงานและ firewall อนุญาต TCP `8085` ใน LAN |
| เปิดเว็บบน Pi ได้ แต่ reader ใช้ไม่ได้ | Reader อีกเครื่องใช้ `localhost` ไม่ได้ ให้ใช้ Pi LAN IP หรือ Tailscale IP |
| `/healthcheck` ผ่าน แต่ `/readyz` เป็น `503` | Grimmory กำลัง start หรือเรียกไม่ถึง ตรวจ `GRIMMORY_BASE_URL` และ log ของ Grimmory; Adapter ไม่ต้องรอ Grimmory ตอน start |
| Metadata หาไฟล์ไม่พบ | ตรวจว่า `NAS_ROOT` มีอยู่และ mount แล้ว รวมถึง Library mapping ชี้ไปยัง subfolder ที่ถูกต้องใต้ `/imports` |
| หา book/hash ไม่เจอ | ตรวจว่า MariaDB address เรียกถึง และบัญชีมี SELECT grants ที่จำเป็น |
| container ปิดหลังแก้ config | รัน `docker compose -f compose.yml config` และดู `docker compose -f compose.yml logs --tail=100 grimmlink-adapter` |

URL ที่ใช้บ่อย:

- หน้า Metadata: `/` หรือ `/api/grimmlink/v2/local/metadata`
- ตรวจ process: `/healthcheck`
- ตรวจว่า Grimmory พร้อมใช้งาน: `/readyz`
- API schema สำหรับ local development: `/docs`

## 🔒 เครือข่ายและความปลอดภัยของข้อมูล

- อย่าเปิด port `8085` สู่อินเทอร์เน็ตสาธารณะหรือทำ port forwarding ที่ router
- ใช้ home LAN ส่วนตัวหรือ Tailscale สำหรับ reader และหน้า Metadata
- เก็บ `.env`, SQLite และ encryption key เป็นส่วนตัว และสำรองไว้ด้วยกัน
- Compose สำหรับ Pi mount `/imports` แบบ read-only และเขียนผ่าน Grimmory API เท่านั้น Adapter ไม่เขียน MariaDB โดยตรง
- ใช้ Adapter worker/replica เดียว จนกว่าจะมี shared session store

## 📖 เอกสารเพิ่มเติม

- [ข้อกำหนด Adapter](docs/ADAPTER_V2_SPEC.md)
- [รายการตรวจสอบ reader/server แบบ end-to-end](docs/E2E_CHECKLIST.md)
- [สรุปส่งมอบและปฏิบัติการ](docs/HANDOFF.md)
- [บันทึกประสิทธิภาพ upstream API](docs/UPSTREAM_PERFORMANCE.md)
