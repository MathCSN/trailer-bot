"""Minuterie fiable : GitHub ne respecte pas les horaires « schedule » (la veille « toutes les 15 min »
ne tournait en réalité que 3 fois par jour). Ce script tourne ~5 h 40 dans GitHub Actions et lance
lui-même les workflows à l'heure, puis se relance.

- veille des nouvelles bandes-annonces : toutes les 15 min ;
- bande-annonce du jour (planning du mercredi) : toutes les 2 h de 7 h à 21 h UTC.

Jamais deux lancements en même temps : ils partagent le groupe « bande-annonce », et un 2e lancement
en attente y remplacerait (annulerait) le premier. On attend donc que la voie soit libre.
"""
import datetime as dt
import os
import subprocess
import time

REPO = os.environ["GITHUB_REPOSITORY"]
RUN_FOR = dt.timedelta(hours=5, minutes=40)
VEILLE_EVERY = dt.timedelta(minutes=15)
DAILY_HOURS = range(7, 22, 2)  # UTC
WORKFLOWS = (".github/workflows/veille.yml", ".github/workflows/daily.yml")


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True)


def busy():
    """Un lancement de la veille ou du planning est-il en cours / en attente ?"""
    r = gh("api", f"repos/{REPO}/actions/runs?per_page=30",
           "--jq", '.workflow_runs[] | select(.status != "completed") | .path')
    if r.returncode != 0:
        return True  # dans le doute, on attend
    return any(line.strip() in WORKFLOWS for line in r.stdout.splitlines())


def dispatch(wf, **inputs):
    args = ["workflow", "run", wf, "--repo", REPO, "--ref", "main"]
    for k, v in inputs.items():
        args += ["-f", f"{k}={v}"]
    r = gh(*args)
    now = dt.datetime.now(dt.timezone.utc).strftime("%H:%M")
    print(f"{now} lancement {wf} {inputs or ''} : {'ok' if r.returncode == 0 else r.stderr.strip()}", flush=True)
    return r.returncode == 0


def main():
    start = dt.datetime.now(dt.timezone.utc)
    next_veille = start
    daily_done = set()
    daily_due = None
    while dt.datetime.now(dt.timezone.utc) - start < RUN_FOR:
        now = dt.datetime.now(dt.timezone.utc)
        slot = now.strftime("%Y-%m-%d %H")
        if now.hour in DAILY_HOURS and slot not in daily_done:
            daily_done.add(slot)
            daily_due = slot
        if daily_due or now >= next_veille:
            if busy():
                pass  # on réessaie à la prochaine minute
            elif daily_due:
                if dispatch("daily.yml", force="false"):
                    daily_due = None
                    time.sleep(90)  # le temps que le lancement apparaisse comme « en cours »
                    continue
            elif dispatch("veille.yml"):
                next_veille = now + VEILLE_EVERY
                time.sleep(90)
                continue
        time.sleep(60)
    # relais : une nouvelle minuterie prend la suite (la planification horaire sert de filet de sécurité)
    dispatch("minuterie.yml")


if __name__ == "__main__":
    main()
