# Document scanning: what each scanner is, and what is left for ClamAV

## The two scanners
| | Local content scanner (`scan-documents --local`) | ClamAV (`scan-documents`, `CLAMAV_HOST`) |
|---|---|---|
| What it does | reads every byte and refuses a file holding the standard EICAR **test** string | sends the file to a running `clamd` (INSTREAM) which checks it against the malware signature database |
| Detects real malware | **no** | yes, as far as its signatures go |
| Where allowed | local and test environments only (the command refuses elsewhere) | any environment; the only one for staging and production |
| Purpose | exercise the whole pending, clean, infected, retry and download lifecycle without a daemon | actual malware protection |

The local scanner is **not** malware protection and must never be described as such. `--trust` (mark everything clean) is not used anywhere in this work, in the demo worker, or as acceptance evidence.
Before a file passes in any environment: type sniffed from content, size limit, stored privately, `scan_status = pending`; only a `clean` file can back a record or be downloaded; an `infected` file is quarantined.

## What is ready
* `ClamdScanner` (INSTREAM client, verdict parsing) with a protocol test.
* `python -m app.cli check-scanner`: proves a configured clamd answers, **passes a clean file and refuses the EICAR test file**; it exits naming the missing piece otherwise. Run it after every change of the scanner host.
* Settings: `CLAMAV_HOST`, `CLAMAV_PORT` (default 3310). The worker command is `python -m app.cli scan-documents` (run it on a schedule or in the worker loop).
* Retry: a scanner failure leaves the files `pending` and the next pass retries them; nothing is decided on a failure.

## To bring ClamAV up (not done here)
1. Run a clamd the application can reach, for example the official image: `docker run -d --name clamav -p 3310:3310 clamav/clamav:stable` (the signature database downloads on first start and takes a few minutes).
2. Set `CLAMAV_HOST=127.0.0.1` and `CLAMAV_PORT=3310` for the backend and the worker.
3. `python -m app.cli check-scanner` must print that a clean file passed and the EICAR test file was refused.
4. Replace `scan-documents --local` with `scan-documents` in the worker loop.

## The exact remaining dependency
ClamAV could not be run in this environment: no `clamd` is installed, and Docker Desktop on this machine is **paused** (it needs to be unpaused by its owner, and the image pulled from a registry). Until step 3 above passes, document scanning is verified only with the content scanner and the protocol test, and malware protection is **not** claimed.
