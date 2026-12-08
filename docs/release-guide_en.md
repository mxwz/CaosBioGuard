# Caos BioGuard - Release & GPG Signature Guide

To guarantee the authenticity and integrity of releases and to stop anyone from publishing malicious code under this project's name, we recommend GPG (GNU Privacy Guard) signing every release.

[**简体中文**](release-guide.md) | [**English**](release-guide_en.md)

## 1. Install GPG
- **Windows**: download and install [Gpg4win](https://gpg4win.org/).
- **macOS**: `brew install gnupg` with Homebrew, or download [GPG Suite](https://gpgtools.org/).
- **Linux (Ubuntu/Debian)**: `sudo apt install gnupg`.

## 2. Generate a GPG key pair
If you do not have a GPG key yet, generate one in a terminal:
```bash
gpg --full-generate-key
```
1. Choose the key type (the default `RSA and RSA` is fine).
2. Choose the key length (`4096` bits recommended).
3. Choose an expiry (never expires, or something like `1y`).
4. Enter your real name, email address (must match your GitHub email) and a comment.
5. Set a strong passphrase to protect your private key.

## 3. Get your key ID
List your keys:
```bash
gpg --list-secret-keys --keyid-format=long
```
Example output:
```
sec   rsa4096/3AA5C34371567BD2 2026-06-29 [SC]
```
`3AA5C34371567BD2` is your key ID.

## 4. Upload the public key to GitHub
1. Export the public key:
   ```bash
   gpg --armor --export 3AA5C34371567BD2
   ```
2. Copy everything from `-----BEGIN PGP PUBLIC KEY BLOCK-----` to the end marker.
3. On GitHub go to `Settings` → `SSH and GPG keys` → `New GPG key`, paste and save.

## 5. Configure GPG signing in local Git
Tell Git your key ID and enable signing globally:
```bash
git config --global user.signingkey 3AA5C34371567BD2
git config --global commit.gpgsign true
```

## 6. Sign a release
When you are ready to release a new version (e.g. `v1.0.0`), create a signed Git tag:
```bash
git tag -s v1.0.0 -m "Release v1.0.0"
```
(GPG will prompt for the private key passphrase.)

Then push the tag to the remote:
```bash
git push origin v1.0.0
```
On GitHub's releases page, the entry carrying that tag automatically shows a green **Verified** badge.

## 7. Sign packaged binaries or archives (optional)
If you distribute prebuilt archives (e.g. `CaosBioGuard-v1.0.0-win64.zip`), you can sign them separately:
```bash
gpg --armor --detach-sign CaosBioGuard-v1.0.0-win64.zip
```
This produces a signature file named `CaosBioGuard-v1.0.0-win64.zip.asc`. Upload that `.asc` alongside the archive as a GitHub Release asset; users can verify it after downloading with:
```bash
gpg --verify CaosBioGuard-v1.0.0-win64.zip.asc CaosBioGuard-v1.0.0-win64.zip
```
