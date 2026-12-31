# Oracle Cloud Always Free Setup Guide (4,000 Students — \$0/month)

This stack runs **PostgreSQL 16 + NITH Attendance API + Caddy (Auto HTTPS)** on a single Oracle Cloud Always Free ARM VM (`2 OCPUs, 12 GB RAM, 50–200 GB SSD`).

## 1. Create the Free VM
1. Sign up at [cloud.oracle.com](https://cloud.oracle.com) (pick **India West / Mumbai** or **India South / Hyderabad** as your home region for lowest latency to Hamirpur).
2. **Compute → Instances → Create Instance**:
   - Image: **Ubuntu 24.04 Minimal (aarch64)**
   - Shape: **Ampere → `VM.Standard.A1.Flex`** → **2 OCPUs, 12 GB RAM**
   - Boot volume: **50 GB** (up to 200 GB total is Always Free)
   - Download your **SSH private key (`.key`)** and click **Create**.
   - *(Tip: If Oracle says "Out of host capacity", switching account to PAYG keeps it **\$0/mo** as long as you stay within 2 OCPUs / 12 GB RAM / 200 GB storage, and unlocks instant provisioning.)*

## 2. Open Ports 80 & 443 (Crucial Oracle Step!)
Oracle blocks HTTP/HTTPS in **two** places by default:
1. **Oracle Console:** Go to your Instance → **Subnet** → **Security List** → **Add Ingress Rules**:
   - Source CIDR `0.0.0.0/0`, Protocol `TCP`, Destination Port `80,443`.
2. **Inside Ubuntu VM (SSH in first):**
   ```bash
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT
   sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT
   sudo netfilter-persistent save
   ```

## 3. Get a Free HTTPS Subdomain (DuckDNS)
1. Go to [duckdns.org](https://www.duckdns.org), sign in, create e.g. **`nith-attend.duckdns.org`**, and point it to your Oracle VM's **Public IPv4**.

## 4. Install Docker & Launch the Server
```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker $USER && newgrp docker

# Upload/clone nith-attendance-tracker onto the VM, then:
cd nith-attendance-tracker/deploy/oracle
cp .env.example .env
nano .env   # Set DOMAIN=nith-attend.duckdns.org and a strong POSTGRES_PASSWORD
docker compose up -d --build
```
Test it in 10 seconds:
```bash
curl https://nith-attend.duckdns.org/api/health
```
Should return: `{"ok": true, "service": "nith-attendance-tracker", "db": "postgres"}`.

## 5. Daily Automated Database Backup (Recommended)
Run `crontab -e` and add:
```cron
0 3 * * * docker exec oracle-db-1 pg_dump -U nith nith_attendance | gzip > ~/backups/nith_$(date +\%F).sql.gz
```
*(Run `mkdir -p ~/backups` once and adjust container name with `docker ps` if needed.)*

## 6. Hardcode Your Final URL Into the APK
Once `https://nith-attend.duckdns.org` responds OK, share that URL with me and I'll hardcode it straight into the Android APK (and hide the Server URL input from students!).
