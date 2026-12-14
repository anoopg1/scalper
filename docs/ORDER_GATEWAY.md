# Order gateway: a static IP for Kite orders

Kite accepts **place, modify and cancel** only from the IP address registered for your API key,
and SEBI requires that address to be yours alone. A 5G, mobile or travelling connection has
neither a fixed nor an exclusive IP. The order gateway gives you one: a small server in Mumbai
with a static IP, which forwards only your order requests.

```
kite-scalp on your computer ──encrypted SSH tunnel──▶ your server (static IP) ──▶ Kite
```

- kite-scalp starts and watches the tunnel itself, and reconnects it after network changes or
  sleep.
- Prices, login and reading orders go direct. Only order requests use the gateway.
- Every 30 seconds the app checks, through the tunnel, that traffic leaves from exactly your
  registered IP. **If it doesn't, orders are refused** with a red banner, never sent from
  another address.
- It works from any network: home, office, phone hotspot.

Cost: the smallest AWS Lightsail plan in Mumbai, about US$5 a month, with the static IP
included. Any Linux server with a static IPv4 address and SSH works the same way, for example
DigitalOcean in Bangalore.

---

## 1. Make an SSH key on your computer (1 minute)

**Mac** (Terminal):
```sh
ssh-keygen -t ed25519 -f ~/.ssh/kite_gateway -N ""
cat ~/.ssh/kite_gateway.pub        # copy this line for step 2
```

**Windows** (PowerShell):
```powershell
ssh-keygen -t ed25519 -f $env:USERPROFILE\.ssh\kite_gateway -N '""'
type $env:USERPROFILE\.ssh\kite_gateway.pub
```

The key has no passphrase, so the app can connect on its own. Keep the `kite_gateway` file
private: it's the key to your server.

## 2. Create the server (5 minutes)

1. Sign in at <https://lightsail.aws.amazon.com> (create an AWS account if needed).
2. **Create instance**:
   - Region: **Mumbai (ap-south-1)**
   - Platform: **Linux/Unix**, blueprint: **OS Only → Ubuntu 24.04 LTS**
   - SSH key pair: **Change SSH key pair → Upload New**, paste the line from step 1
   - Plan: the smallest one **with a public IPv4 address**
   - Name: `kite-gateway`, then **Create instance**
3. Open the instance → **Networking**:
   - **Attach static IP** → create one and attach it. Write it down, e.g. `13.200.10.20`. This
     is your static IP.
   - Under **IPv4 Firewall**, keep only **SSH (22)** and delete the HTTP (80) rule. Nothing else
     needs to be open.

## 3. Check it works (1 minute)

From your computer:
```sh
ssh -i ~/.ssh/kite_gateway ubuntu@13.200.10.20 "curl -s https://api64.ipify.org"
```
Type `yes` the first time. It should print your static IP. (Windows: use
`$env:USERPROFILE\.ssh\kite_gateway` as the key path.)

Optional but recommended, once:
```sh
ssh -i ~/.ssh/kite_gateway ubuntu@13.200.10.20 "sudo apt update && sudo apt -y upgrade"
```
Ubuntu then installs security updates by itself.

## 4. Register the IP with Kite (2 minutes)

In the Kite developer console, where your static IP is set for this app, replace the old
address with the server's static IP (`13.200.10.20` in this example). The IPv6 address that
was rejected before (`2401:4900:…`) is no longer needed.

## 5. Tell kite-scalp (1 minute)

Open **Settings → Order gateway (static IP)**:

| Field | Value |
|---|---|
| Server address | `13.200.10.20` (your static IP) |
| Registered static IP | `13.200.10.20` (the same) |
| SSH user | `ubuntu` |
| SSH port | `22` |
| SSH key file | `~/.ssh/kite_gateway` (Windows: `C:\Users\<you>\.ssh\kite_gateway`) |

**Save settings → Restart now to apply**, then click **Test gateway**. It should say
**OK: orders leave from 13.200.10.20**. Diagnostics shows the same. Done.

---

## Day to day

Nothing changes: start the app as usual. The tunnel comes up by itself within a few seconds.
If it can't connect (server stopped, no internet), a red banner says **Order gateway not
confirmed** and orders aren't sent until it recovers. Restarts after a network change are
automatic.

The server must be running during market hours. Lightsail keeps it on unless you stop it.

## Troubleshooting

| Message | Cause and fix |
|---|---|
| "cannot reach the internet through the gateway" | The tunnel can't connect. Check that the server is running in Lightsail, then run step 3's command. "Permission denied (publickey)" there means the key file in Settings isn't the one uploaded in step 2. |
| "traffic leaves from X, not the registered Y" | The Registered static IP field doesn't match the server, or the static IP was detached. Fix the field or re-attach the IP. |
| Kite says "IP … is not allowed" while the gateway shows OK | The IP in the Kite developer console doesn't match the server's static IP (step 4). |
| "SSH key file not found" when saving | Check the path. On Windows use the full path. |

## Security notes

- The server only accepts SSH logins with your key; there are no passwords. Only port 22 is open.
- Kite's own HTTPS encrypts order requests from end to end. The server forwards bytes it can't
  read or alter.
- The tunnel runs as you on your computer, through the system `ssh`. kite-scalp never stores
  the key's contents, only its path.
