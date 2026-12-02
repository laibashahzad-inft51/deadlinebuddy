# Deploying DeadlineBuddy on AWS EC2 (Docker)

## 1. Push code to GitHub
    cd 2_Source_Code
    # replace Dockerfile with deploy/Dockerfile, add docker-compose.yml + .dockerignore
    git init && git add . && git commit -m "DeadlineBuddy"
    git remote add origin https://github.com/<you>/deadlinebuddy.git
    git push -u origin main
(.env is in .gitignore - never push tokens)

## 2. Launch EC2
- AWS Console -> EC2 -> Launch instance
- AMI: Ubuntu 24.04 LTS | Type: t3.micro / t2.micro (free tier)
- Key pair: create + download .pem
- Security group: allow SSH (22) from My IP only. Bot uses polling, so no inbound HTTP port is needed.
- Storage: 8-15 GB

## 3. Connect and install Docker
    chmod 400 key.pem
    ssh -i key.pem ubuntu@<EC2_PUBLIC_IP>
    sudo apt update && sudo apt install -y docker.io docker-compose-v2 git
    sudo usermod -aG docker ubuntu && exit      # log in again

## 4. Run the bot
    git clone https://github.com/<you>/deadlinebuddy.git && cd deadlinebuddy
    nano .env        # TELEGRAM_BOT_TOKEN=... GEMINI_API_KEY=...
    docker compose up -d --build
    docker compose logs -f      # should show "DeadlineBuddy is running..."

## 5. Test
Send /start to the bot on Telegram, add a task, then `docker compose restart` and /list to prove data persists.

## Useful commands
    docker ps | docker compose logs --tail 50 | docker compose down
    git pull && docker compose up -d --build    # update to new version
