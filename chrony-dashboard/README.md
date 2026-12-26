# Chrony Tracking Dashboard

This is a simple Python-based dashboard meant to track Chrony timing information and display it over HTTP.

It also includes a light, dark, and 'TrueTime' vintage theme.

## Screenshot

<p align="center"><img alt="Chrony Dashboard" src="/resources/chrony-dashboard.jpg" height="auto" width="600"></p>

## Installation

Set `chrony_dashboard_enabled: true` in `config.yml` (and `chrony_dashboard_port`, if the time status page already uses port 80), then run the playbook:

```
ansible-playbook main.yml
```

Or manually:

```
sudo mkdir -p /opt/chrony-dashboard
sudo cp chrony_dashboard.py chart.umd.min.js /opt/chrony-dashboard/
sudo cp chrony-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now chrony-dashboard
```

## Configuration

Inside `chrony_dashboard.py`, there are a few configuration options:

  - `DASH_PORT`: HTTP Port the dashboard will run on
  - `DASH_DB`: Path to the SQLite database where chrony stats will be stored
  - `DASH_POLL`: Poll interval, in seconds
  - `DASH_RETENTION`: Days of history to keep
  - `DASH_IFACE`: Can be used to specify an interface for network throughput statistics e.g. `DASH_IFACE=eth0`.

## PPS light with a PHC refclock

The PPS light blinks while chrony's selected source is a PPS refclock. On a setup where the GPS PPS goes to a NIC and `ts2phc` disciplines its PHC (e.g. a TimeHAT with `chrony_discipline_clock: true`), chrony's source is the PHC and it never sees the pulse. There the light, and the `pps lost` / `pps fix` events, follow `ts2phc` instead: lit while it has logged a locked (`s2`) offset in the last 10 seconds.

That needs `ts2phc` logging at level 6 (the playbook default) and journal read access, which the unit grants with `SupplementaryGroups=systemd-journal`.

## Resetting the Database

If you'd like to reset the database, for any reason, stop the service, delete the database files, and restart the service:

```
sudo systemctl stop chrony-dashboard
sudo rm -f /var/lib/chrony-dashboard/chrony.db{,-wal,-shm}
sudo systemctl start chrony-dashboard
```

If you just want to empty the database—even while the service is running, and you have the `sqlite3` CLI installed:

```
sudo sqlite3 /var/lib/chrony-dashboard/chrony.db 'DELETE FROM tracking; DELETE FROM events; VACUUM;'
```
