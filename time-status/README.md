# Time Status

A compact, public status page for the Time Pi: GNSS lock, PHC and system clock offsets, stability over time, satellites, and how this clock compares to other NTP servers.

Python 3 stdlib only (no pip packages, no JS libraries). History is kept in SQLite as 30-second aggregates (lock state and satellite counts per minute): about 10 MB per month, or 25 MB with the detail sections on, kept for 90 days by default. Charts cover the last 10 minutes, 30 minutes, 1, 6 or 24 hours, 7 or 30 days.

## Data sources

| What | Where it comes from |
| --- | --- |
| PHC vs GPS PPS offset, servo state, frequency | `ts2phc` log lines in the journal (needs `ts2phc_logging_level: 6`, the default) |
| System clock vs PHC offset | `phc2sys` log lines (needs `phc2sys_logging_level: 6`), or chrony's PHC refclock (`chronyc sources`, every 15 s) when `chrony_discipline_clock: true` |
| Fix, satellites, C/N₀, DOP, GPS−UTC | `gpsd` JSON on `localhost:2947` (PDOP shows as "TIME mode" when gpsd reports 99.99, i.e. a timing receiver at a fixed position) |
| Constellation time offsets (GPS, Galileo, GLONASS, BeiDou vs UTC(k); Galileo and GLONASS vs GPS) | Median of each healthy satellite's broadcast value in [Galmon](https://galmon.eu)'s `svs.json`, polled every 15 minutes |
| UTC minus each GNSS's broadcast UTC, after the fact | The last day in Section 4 of the latest [BIPM Circular T](https://www.bipm.org/en/time-ftp/circular-t) (monthly), checked every 6 hours |
| Stratum, reference, other NTP servers | `chronyc -h 127.0.0.1` `tracking`, `sources`, `sourcestats` (unprivileged UDP monitoring port); servers configured by hostname show that name (`chronyc -N`), pool members show their IP |

The footer dots show whether each data source (gpsd, chrony, ts2phc, and phc2sys if it logs offsets) has reported in the last 10 seconds.

The Allan deviation chart is computed every 10 minutes from the per-minute mean frequency correction of ts2phc (the NIC oscillator vs GPS) and phc2sys or chrony (the Pi's oscillator vs the PHC) over all stored history (`DASH_RETENTION`). A point at τ needs about 7τ of data, in runs longer than 2τ; gaps of up to 10 minutes (e.g. a restart) are bridged by holding the last frequency, so long τ fills in over weeks. Short τ includes GPS PPS noise and servo action, so the chart also draws an estimated PPS noise floor (√3·σ/τ, from the 24h PHC σ).

"Locked" means ts2phc reported servo state `s2` for at least half of the samples in a minute. Offset statistics only include locked samples. The NTP servers in `chrony.conf` (`pool ... noselect` by default) are used for comparison only; their offsets include network path asymmetry, so a few hundred µs is normal.

## Detail sections

Set `time_status_detail: true` (`DASH_DETAIL=1`) to add what the [chrony dashboard](../chrony-dashboard/README.md) shows, in this page's style, so one page covers everything:

  - **System clock (chrony):** system time, last and RMS offset, frequency, residual frequency, skew, root delay and dispersion, the selected source with its reach and estimated error, how many sources are combined, and the NMEA offset, each as a live value and (all but system time and reach) a history chart, plus SoC temperature history.
  - **NTP service:** requests answered and dropped per second, clients seen and active in the last hour, and network throughput.
  - **Events:** reboots, chrony restarts, clock steps, changes of the selected source and changes of the headline status, listed and marked on every time chart with a dashed line.
  - "Last rx" and "Measured" (unadjusted offset) columns in the NTP sources table.

| What | Where it comes from |
| --- | --- |
| chrony's tracking values, selected source, NMEA offset | The same `chronyc tracking`, `sources` and `sourcestats` calls as above, every 15 s |
| NTP requests, drops and clients | `chronyc serverstats` and `chronyc clients`, read by the `time-status-ntp` helper service (see Security) |
| Network throughput | `/proc/net/dev`, every interface except `lo` (or those in `DASH_IFACE`) |
| chrony restarts, clock steps, source changes | chronyd's log lines in the journal |
| Reboots | A change of the kernel's boot ID between runs |

It is off by default because it says more about the host than a public page should (reboots, how many clients it serves, how busy its network is). History is kept every 30 seconds in the same database. Events are only recorded while the service is running, and nothing is carried over from the chrony dashboard's own database.

## Installation

Set `time_status_enabled: true` in `config.yml` (and optionally `time_status_title`, e.g. `time.jeffgeerling.com`), then run the playbook:

```
ansible-playbook main.yml
```

Or manually:

```
sudo mkdir -p /opt/time-status
sudo cp time_status.py index.html /opt/time-status/
sudo cp ../templates/time-status.unit.j2 /etc/systemd/system/time-status.service  # then fill in the {{ }} values
sudo systemctl daemon-reload
sudo systemctl enable --now time-status
```

For the detail sections, also install `../templates/time-status-ntp.unit.j2` as `time-status-ntp.service` and enable it.

## Configuration

Environment variables (set in the systemd unit):

  - `DASH_BIND`: listen address (default all; use `127.0.0.1` behind a local reverse proxy)
  - `DASH_PORT`: HTTP port (default `80`)
  - `DASH_GPSD_PORT`: gpsd port on localhost (default `2947`)
  - `DASH_TITLE`: page heading
  - `DASH_RETENTION`: days of history to keep (default `90`)
  - `DASH_GALMON_URL`: Galmon JSON to poll for constellation time offsets (default `https://galmon.eu/svs.json`; set to an empty string to disable)
  - `DASH_CIRT_URL`: BIPM directory to check for new Circular T issues (default `https://webtai.bipm.org/ftp/pub/tai/Circular-T/cirt/`; set to an empty string to disable)
  - `DASH_DB`: SQLite path (default `/var/lib/time-status/time-status.db`)
  - `DASH_DETAIL`: set to `1` to show the detail sections (default off)
  - `DASH_IFACE`: network interfaces to count for throughput, comma-separated (default all except `lo`)
  - `DASH_NTP_STATS`: file the `time-status-ntp` helper writes and the page reads (default `/run/time-status-ntp/stats.json`)

To show a block of text below the stats (e.g. NTP client instructions), put an HTML snippet in `info.html` next to `time_status.py` (the `time_status_info` playbook variable), and restart the service. Scripts and styles in it are blocked by the page's CSP.

## Security

The page is meant to face the internet, so it exposes as little as possible:

  - **Fixed routes only:** `/`, `/api/status` and `/api/history?range=10m|30m|1h|6h|24h|7d|30d` (exact match), `GET`/`HEAD` only. No static file serving, no parameters reach SQL (all queries are parameterized).
  - **Nothing that leaks location or the LAN:** gpsd latitude/longitude are never read, per-satellite PRN/azimuth/elevation are dropped (with a timestamp they'd reveal the antenna's location), and private-range NTP source addresses show as "LAN server N". Host uptime isn't published.
  - **No chrony admin access:** chronyc talks to the read-only UDP monitoring port, never chronyd's admin socket, so even a compromised dashboard can't change the time being served. `serverstats` and `clients` do need that socket, so with the detail sections on a separate `time-status-ntp` service runs `time_status.py --ntp-stats` as chrony's own user, sandboxed and with no network listener, and writes only five numbers (a timestamp, the two request counters and the two client counts) to a file under `/run` that the page reads. Client addresses never leave that helper, and the process that serves HTTP still has no admin access.
  - **Detail sections are for private pages:** with `time_status_detail` on, the page also publishes reboot times, chrony restarts, NTP load and network throughput. Leave it off on a page the internet can reach.
  - **Least privilege:** runs as a throwaway `DynamicUser` in a sandboxed unit (`ProtectClock`, `ProtectSystem=strict`, syscall filter, etc.) with only the `systemd-journal` group, for ts2phc/phc2sys offsets. Check with `systemd-analyze security time-status`.
  - **DoS limits:** at most 32 concurrent connections, a 10 s socket timeout, single-flight 30 s caching of DB queries, and `CPUQuota`/`MemoryMax`/`Nice` so a flood can't starve the time daemons. A CDN or reverse proxy in front is still a good idea.
  - **Browser:** strict `Content-Security-Policy` (hash-pinned inline script/style, `connect-src 'self'`, no framing); all API strings are inserted with `textContent`.
  - **Outbound requests:** only the Galmon poll and the BIPM Circular T check (HTTPS, fixed URLs, 30 s timeout); responses are size-capped and only numeric offset fields are kept.
  - **Untrusted input:** gpsd JSON is size-capped and type-checked; chronyc and journal fields are length-capped and parsed as numbers before use.

CI runs `pylint`, `bandit` and an HTTP smoke test on the script.

`/api/history` sends `Cache-Control: max-age=30` so a CDN can cache it; `/api/status` is `no-store`, since it's used to estimate the visitor's clock offset.

## Resetting the database

```
sudo systemctl stop time-status
sudo rm -f /var/lib/time-status/time-status.db{,-wal,-shm}
sudo systemctl start time-status
```
