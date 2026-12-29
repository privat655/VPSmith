# VPSmith

VPSmith sets up a VPS, updates its apps and brings them back with their data on a new server. The web interface runs on your computer and controls the VPS with Ansible over SSH. It is available in English and German and starts in the language of your browser.

VPSmith Studio keeps one encrypted project per server. Changes to packages are saved in Git. Nothing changes on the server until you have reviewed and confirmed it.

## Install Studio

Install Studio on your computer with **Ubuntu 26.04 LTS (amd64)**. You need Git, internet access and a normal user account with `sudo`.

```sh
git clone --branch v1.6.0 https://github.com/privat655/VPSmith.git
cd VPSmith
bash deploy/vpsmith install
~/.local/bin/vpsmith start
```

If the browser does not open by itself, open the link from the terminal on the same computer. `~/.local/bin/vpsmith stop` stops Studio and encrypts the open project again.

## Install n8n on a new VPS

The [Core](packages-examples/core-ubuntu26-podman/) sets up rootless Podman, Caddy and Authelia. The [n8n package](packages-examples/n8n-podman/) installs n8n with PostgreSQL. Replace `example.org` with your domain.

1. Create a project. The **setup** guides you through five steps.
2. **Source:** choose **Store locally**, or connect a private GitHub repository. You choose this once per project.
3. **Core:** take **Ubuntu 26.04 + Podman**.
4. **Server:** enter the server address `vps.example.org` and the base domain `example.org`.
5. **Connect:** create a VPS with Ubuntu 26.04 (amd64) at your provider and paste the cloud-init. Allow SSH (TCP 22) from your computer, and HTTP and HTTPS (TCP 80 and 443). Add one A record each for `vps.example.org`, `auth.example.org` and `n8n.example.org` with the IPv4 address of the VPS. Then choose **Check connection**.
6. **Install:** enter a password for Authelia, review the install and confirm it.
7. Open **Packages**, view the example **n8n** and choose **Use this**. Then open the package, enter the host name `n8n.example.org`, review the install and confirm it.

Open `https://n8n.example.org`. Log in to Authelia first to reach n8n.

## Change and update

Edit the files of a package and choose **Save and review**. The review shows the changed files and each step on the server. One confirmation creates the new version, backs up the data, installs the version and checks it. **Change configuration** on the page of a package changes addresses, passwords and other values without a new version.

## Back up your data

The **project file** has the Git history, SSH keys, secrets and the key to the backups. The **backups** have the data of each package. To restore, you need both and the project password.

The easiest way is an external S3 storage such as Backblaze B2: open **Backups** and choose **Change storage locations**. Backups go straight from the server to the storage, encrypted, and only changes are transferred.

Without one, open **Backups**, choose **Back up all** and then **Export**. Copy the export and `~/.local/share/vpsmith/backups/` to another disk. Keep the password separately.

## Documentation

These guides are in German.

- [Backups and restore](docs/sicherungen.md)
- [Run and update Studio](docs/betrieb.md)
- [Your own packages, development and tests](docs/entwicklung.md)
