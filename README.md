<img src="static/logo.svg" alt="Dropzone logo" width="72" height="72">

# Dropzone

Tiny private file hosting for low-power boards like the Raspberry Pi 2. One Flask app, one folder of files, two sites:

| Site | Default address | Who can reach it | What it does |
|---|---|---|---|
| Public | `127.0.0.1:8080` | Internet, via cloudflared | Read-only. List, filter, download. No login, rejects anything but GET/HEAD |
| Private | `0.0.0.0:8081` | LAN + Tailscale only | Password login, upload (drag and drop, progress bar), download, delete |

Everything lives in a single folder (`files/` by default). Whatever is in it shows up on both sites. Hidden files, symlinks and subfolders are ignored.

Runs on waitress (pure Python, no compiling) as one process, so idle memory stays around 30-40 MB.

## Project layout

```
dropzone/
  dropzone.py          the Flask app (both sites)
  requirements.txt
  dropzone.service     systemd unit
  templates/           HTML (base, public, private, login, error, _list shared by both sites)
  static/style.css     all styling, light and dark follow the system theme
  static/app.js        filter, upload progress, two-step delete (about 150 lines, no libraries)
  dropzone.json        created on first run
  files/               created on first run
```

The pages send no inline styles or scripts, and the Content-Security-Policy only allows files from the site itself. Edit `static/style.css` to restyle: colours are CSS variables at the top. Restart the service after changing a template (static files reload on their own).

## Install (Pi / DietPi)

```bash
sudo useradd -r -m -d /opt/dropzone dropzone
sudo cp -r dropzone.py requirements.txt templates static /opt/dropzone/
sudo chown -R dropzone: /opt/dropzone
cd /opt/dropzone
sudo -u dropzone pip3 install -r requirements.txt --user --break-system-packages
sudo -u dropzone python3 dropzone.py --set-password
```

Try it:

```bash
sudo -u dropzone python3 dropzone.py
```

Run it on boot:

```bash
sudo cp dropzone.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now dropzone
```

If your files should live on a USB drive or SSD, set `files_dir` in `dropzone.json` (see below) and make sure the `dropzone` user can write there. Upload temp data is kept on the same disk as `files_dir`, not in `/tmp`, because `/tmp` is often RAM on small boards.

## Public site through cloudflared

Point the tunnel at the public port only. Never at 8081.

```yaml
# /etc/cloudflared/config.yml
tunnel: <TUNNEL-ID>
credentials-file: /etc/cloudflared/<TUNNEL-ID>.json
ingress:
  - hostname: files.example.com
    service: http://127.0.0.1:8080
  - service: http_status:404
```

Quick test without a domain: `cloudflared tunnel --url http://127.0.0.1:8080`

## Private site on LAN + Tailscale

The private site binds to all interfaces and only answers requests from private, loopback and Tailscale addresses (`allowed_networks`), so even a stray port-forward on your router will not expose it.

- LAN: `http://<pi-lan-ip>:8081`
- Tailscale: `http://<pi-tailscale-ip>:8081` or `http://<pi-name>:8081` with MagicDNS

Want HTTPS inside your tailnet? Run `sudo tailscale serve --bg 8081` and use the URL it prints.

## Config (`dropzone.json`, created on first run)

| Key | Default | Notes |
|---|---|---|
| `files_dir` | `./files` | The folder that holds everything |
| `public_host` / `public_port` | `127.0.0.1` / `8080` | Keep on loopback |
| `private_host` / `private_port` | `0.0.0.0` / `8081` | |
| `max_upload_mb` | `10240` | Largest single upload in MB (10 GB). Peak disk use during an upload is about twice the upload size, so a 10 GB upload needs roughly 20 GB free |
| `min_free_mb` | `200` | Uploads are refused if they would drop free space below this |
| `threads` | `4` | Worker threads per site |
| `allowed_networks` | LAN, loopback, Tailscale | Private site only |

The file is created with `chmod 600` and also holds the password hash and session secret. Change the password any time with `python3 dropzone.py --set-password` (restart afterwards).

## Notes

- Uploaded filenames are sanitised (`secure_filename`), so characters like å/ä/ö become a/a/o. Name clashes become `name (1).ext`.
- All downloads are sent as attachments, so uploaded HTML/SVG is never rendered in the browser. Range requests work, so downloads can resume.
- Login is rate-limited (5 wrong tries, then a 5 minute lock per IP) and all POSTs need a CSRF token.
- Cloudflare's terms restrict serving large amounts of non-web content (video, big archives) through their proxy on free plans. Fine for occasional file sharing, but worth knowing before sharing anything heavy publicly.