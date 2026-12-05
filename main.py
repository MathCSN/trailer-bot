"""Bot de bandes-annonces (Instagram + Facebook automatiques, TikTok à la main).

  python main.py --cfilm 1000004528            # un film précis (id AlloCiné)
  python main.py --latest 1                    # la dernière BA pas encore publiée
  python main.py --latest 1 --publish          # ... et la publie sur Instagram et Facebook
  python main.py --news --publish              # seulement une nouveauté (AlloCiné ou YouTube officiel)
  python main.py --cfilm 1000004528 --preview  # rendu rapide de 15 s pour vérifier le décor
"""
import argparse
import datetime as dt
import json
import os
import re
import shutil
import sys
import unicodedata
from pathlib import Path

from PIL import Image

import allocine
import caption
import logos
import news as newsmod
import render
import theme

ROOT = Path(__file__).parent
STATE, SEEN, CONFIG, REDO, load = newsmod.STATE, newsmod.SEEN, newsmod.CONFIG, newsmod.REDO, newsmod.load


def slug(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:50]


def candidates(cfg, posted):
    """Films qui sortent bientôt (liste « Prochainement » d'AlloCiné), du plus proche au plus lointain.

    Seuls les films pas encore sortis sont pris (max_days_after_release = 0 par défaut) ; si la liste est
    épuisée, on se rabat sur les dernières bandes-annonces mises en ligne."""
    today = dt.date.today()
    grace = dt.timedelta(days=cfg.get("max_days_after_release", 0))
    # « release_day » : uniquement les films qui sortent ce jour-là de la semaine (en France : le mercredi)
    target = None
    if cfg.get("release_day") is not None:
        target = today + dt.timedelta(days=(cfg["release_day"] - today.weekday()) % 7)
    seen = set()
    sources = (allocine.upcoming_trailers(),) if target else (allocine.upcoming_trailers(), allocine.latest_trailers())
    rank = {v: i for i, v in enumerate(cfg.get("versions") or ["VF", "VOSTFR"])}  # ordre = préférence
    rank_any = {**rank, "": len(rank)}  # sans mention de version : tranché après lecture de la fiche
    for source in sources:
        # une seule bande-annonce par film : la meilleure version disponible (VF avant VOSTFR)
        best = {}
        for t in source:
            v = allocine.version(t["label"])
            if t["cfilm"] in posted or t["cfilm"] in seen or not allocine.is_trailer(t["label"]) or v not in rank_any:
                continue
            if t["cfilm"] not in best or rank_any[v] < rank_any[allocine.version(best[t["cfilm"]]["label"])]:
                best[t["cfilm"]] = t
        found = []
        for t in best.values():
            seen.add(t["cfilm"])
            info = allocine.film(t["cfilm"])
            if not info["release_date"] or allocine.effective_version(t["label"], info) not in rank:
                continue
            rel = dt.date.fromisoformat(info["release_date"])
            if rel < today - grace:
                continue  # déjà sorti (ou ressortie d'un vieux film)
            if target and rel != target:
                continue  # pas un film du prochain mercredi
            found.append((rel, t, info))
        for rel, t, info in sorted(found, key=lambda x: x[0]):
            yield t, info


def due_now(cfg, posted, remaining, now=None):
    """Étale les films du mercredi jusqu'au mardi soir : publie seulement si c'est « l'heure ».

    Intervalle visé = temps restant avant mercredi 0h / nombre de films restants, recalculé à chaque
    lancement (le rythme se corrige tout seul). Pendant une semaine « rush » (rush_until), on publie
    à chaque créneau."""
    now = now or dt.datetime.now()
    today = now.date()
    target = today + dt.timedelta(days=(cfg["release_day"] - today.weekday()) % 7)
    if cfg.get("rush_until") and target <= dt.date.fromisoformat(cfg["rush_until"]):
        return True, "semaine rush : on publie à chaque créneau"
    deadline = dt.datetime.combine(target, dt.time(0, 0))  # mercredi 0h
    hours_left = (deadline - now).total_seconds() / 3600
    if hours_left <= 0 or remaining <= 0:
        return remaining > 0, "jour de sortie"
    interval = hours_left / remaining
    dates = [dt.datetime.fromisoformat(v["date"]) for v in posted.values() if v.get("date")]
    last = max(dates) if dates else None
    if last is None or (now - last).total_seconds() / 3600 >= interval - 1:
        return True, f"{remaining} film(s) restant(s), un toutes les {interval:.1f} h"
    return False, f"prochain film dans {interval - (now - last).total_seconds() / 3600:.1f} h ({remaining} restant(s))"


def redo_job(cfilm, posted):
    """Film à refaire : même bande-annonce qu'avant si elle est encore en ligne, sinon la meilleure."""
    trailers = allocine.film_trailers(cfilm)
    old = posted.get(cfilm, {}).get("cmedia")
    t = next((t for t in trailers if t["cmedia"] == old), None) or allocine.pick_trailer(trailers)
    if not t:
        raise RuntimeError("plus aucune bande-annonce sur AlloCiné")
    return {**t, "redo": True}, allocine.film(cfilm)


def replace_old(old, entry):
    """Supprime l'ancienne publication ratée une fois la nouvelle en ligne (réseau par réseau)."""
    done = {}
    fb_old = (old.get("facebook") or {}).get("video_id")
    if fb_old and (entry.get("facebook") or {}).get("video_id"):
        import facebook
        done["facebook"] = "supprimée" if facebook.delete_video(fb_old) else f"à supprimer à la main ({fb_old})"
    ig_old = (old.get("instagram") or {}).get("media_id")
    if ig_old and (entry.get("instagram") or {}).get("media_id"):
        import instagram
        done["instagram"] = "supprimée" if instagram.delete_media(ig_old) else f"à supprimer à la main ({ig_old})"
    return done


def make(trailer, info, cfg, preview=False):
    info = {**info, "version": allocine.effective_version(trailer["label"], info)}
    work = ROOT / "cache" / info["cfilm"]
    work.mkdir(parents=True, exist_ok=True)
    print(f"▶ {info['title']} — {trailer['label']}")

    if trailer.get("youtube"):  # nouveauté repérée sur une chaîne YouTube officielle
        import youtube
        mp4 = youtube.download(trailer["youtube"], work / f"trailer_yt_{trailer['youtube']}.mp4")
    else:
        mp4 = allocine.download(allocine.trailer_mp4(trailer["cmedia"], trailer["cfilm"]), work / f"trailer_{trailer['cmedia']}.mp4")
    poster = allocine.download(info["poster"], work / "poster.jpg") if info.get("poster") else None
    stills = [str(allocine.download(u, work / f"still{i}.jpg")) for i, u in enumerate(info["stills"][:10])]
    if not poster:  # pas d'affiche : on prend une image de la BA
        poster = work / "poster.jpg"
        render.subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", "20", "-i", str(mp4), "-frames:v", "1", str(poster)], check=True)
    if not stills:  # pas de photos : images extraites de la BA
        dur = render.probe_duration(mp4)
        for i, f in enumerate((0.2, 0.45, 0.7)):
            p = work / f"still{i}.jpg"
            render.subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur * f:.1f}", "-i", str(mp4), "-frames:v", "1", str(p)], check=True)
            stills.append(str(p))

    crop = render.detect_crop(mp4)
    cut_at = render.branded_end(mp4)
    if cut_at:
        print(f"  carton de marque détecté à la fin : vidéo coupée à {cut_at:.1f} s")
    if crop:
        render.set_layout(crop[0] / crop[1])
    else:
        w, h = map(int, render.subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                                               "stream=width,height", "-of", "csv=p=0", str(mp4)],
                                              capture_output=True, text=True).stdout.strip().split(","))
        render.set_layout(w / h)

    cut, frames = None, []
    if cfg.get("cutout", True):
        # candidats : photos officielles + images extraites de la bande-annonce
        frames = []
        dur = render.probe_duration(mp4)
        vf = ["-vf", "crop=%d:%d:%d:%d" % crop] if crop else []
        for i in range(24):
            p = work / f"frame{i:02d}.jpg"
            if not p.exists():
                render.subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{dur * (0.05 + 0.037 * i):.1f}",
                                       "-i", str(mp4), *vf, "-frames:v", "1", "-q:v", "2", str(p)], check=True)
            frames.append(str(p))
        cut = render.best_cutout(stills + frames, work)
    try:
        film_logos = logos.for_film(info)
    except Exception as e:  # les logos sont un bonus : jamais bloquant
        print("  logos indisponibles :", e)
        film_logos = []
    assets = {"poster": str(poster), "stills": stills, "cutout": cut, "logos": film_logos}
    theme_name, accent = render.build_layers(info, assets, work, cfg)
    pdir = work / f"particles_{theme_name}"
    if not (pdir / "0000.png").exists():
        theme.render_particles(theme.THEMES[theme_name]["particles"], accent, pdir)
    print(f"  ambiance : {theme_name}  accent : {accent}  recadrage : {crop}")

    out_dir = ROOT / "output"
    out_dir.mkdir(exist_ok=True)
    name = f"{dt.date.today()}_{slug(info['title'])}"
    # vignette : une vraie scène du film (et pas la 1re image, souvent un fond uni)
    dur = render.probe_duration(mp4)
    timed = [(dur * (0.05 + 0.037 * i), f) for i, f in enumerate(frames)]
    cover_t = render.best_scene_time(mp4, crop, frames=timed or None, cache_dir=work)
    render.still_preview(work, mp4, pdir, out_dir / f"{name}.png", crop=crop, at=cover_t)
    Image.open(out_dir / f"{name}.png").convert("RGB").save(out_dir / f"{name}_cover.jpg", quality=92)
    info = {**info, "cover": str(out_dir / f"{name}_cover.jpg"), "cover_ms": int(cover_t * 1000)}
    out = out_dir / f"{name}{'_preview' if preview else ''}.mp4"
    render.compose(mp4, work, pdir / "%04d.png", out, accent, crop=crop,
                   max_seconds=15 if preview else (cut_at or cfg.get("max_seconds")), preview=preview)
    text = caption.build(info, cfg.get("handle"))
    (out_dir / f"{name}.txt").write_text(text)
    print(f"  ✔ {out}")
    return out, text, info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cfilm", help="id AlloCiné du film (fichefilm_gen_cfilm=XXXX)")
    ap.add_argument("--latest", type=int, default=0, help="nombre de nouvelles BA à traiter")
    ap.add_argument("--preview", action="store_true", help="rendu rapide de 15 s")
    ap.add_argument("--publish", action="store_true", help="publier sur Instagram et Facebook")
    ap.add_argument("--force", action="store_true", help="ignorer l'étalement (lancement manuel)")
    ap.add_argument("--news", action="store_true", help="seulement les nouveautés (veille toutes les 15 min)")
    a = ap.parse_args()
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg est requis")

    cfg = load(CONFIG, {})
    posted = load(STATE, {})
    seen = set(load(SEEN, []))
    jobs = []
    if a.cfilm:
        t = allocine.pick_trailer(allocine.film_trailers(a.cfilm))
        if not t:
            sys.exit("Aucune bande-annonce trouvée pour ce film")
        jobs.append((t, allocine.film(a.cfilm)))
    elif a.latest or a.news:
        if SEEN.exists():
            news = newsmod.fresh_trailers(cfg, posted, seen)
        else:  # premier lancement : on mémorise l'existant, seules les futures BA seront des nouveautés
            seen.update(t["cmedia"] for t in allocine.recent_trailers())
            news = []
        SEEN.write_text(json.dumps(sorted(seen)))
        redo = load(REDO, [])
        if (news or redo) and newsmod.too_soon(cfg, posted) and not a.force:
            print("▶ Nouveauté / vidéo à refaire en attente : publication précédente trop récente")
            return
        if news:
            print(f"▶ Nouveauté : {news[0][1]['title']} (sortie le {news[0][1]['release_date_fr']})")
            jobs = news
        elif redo:  # vidéo ratée à republier (une par créneau, l'ancienne est ensuite supprimée)
            cfilm = redo[0]
            try:
                jobs = [redo_job(cfilm, posted)]
                print(f"▶ On refait : {jobs[0][1]['title']} ({len(redo) - 1} autre(s) ensuite)")
            except Exception as e:
                print(f"  ⚠ impossible de refaire {cfilm} : {e}")
                REDO.write_text(json.dumps(redo[1:]))
                return
        elif a.news:
            print("Rien de nouveau.")
            return
        else:
            pending = list(candidates(cfg, posted))
            if pending and cfg.get("release_day") is not None and not a.force:
                ok, why = due_now(cfg, posted, len(pending))
                print("▶ Planning :", why)
                if not ok:
                    return
            jobs = pending
    else:
        ap.print_help()
        return

    done, failed = 0, []
    for t, info in jobs:
        if done >= max(a.latest, 1):
            break
        try:
            out, text, info = make(t, info, cfg, preview=a.preview)
        except Exception as e:  # BA inutilisable (ex. vidéo hébergée seulement sur Dailymotion) : on passe à la suivante
            print(f"  ⚠ {info['title']} ignoré : {e}")
            failed.append(info["title"])
            if a.publish:
                seen.add(t["cmedia"])
                SEEN.write_text(json.dumps(sorted(seen)))
                if t.get("redo"):
                    REDO.write_text(json.dumps([c for c in load(REDO, []) if c != info["cfilm"]]))
            continue
        done += 1
        entry = {"title": info["title"], "cmedia": t["cmedia"], "file": str(out), "date": str(dt.datetime.now())}
        if a.publish and not a.preview:
            # chaque réseau est indépendant : une erreur sur l'un ne bloque pas l'autre
            # TikTok : publication à la main (TikTok refuse les apps à usage personnel), via la notification
            if os.environ.get("INSTAGRAM_TOKEN"):
                import instagram
                try:
                    entry["instagram"] = instagram.post_reel(out, text, cover=info.get("cover"))
                except Exception as e:
                    entry["instagram"] = {"error": str(e)}
                print("  Instagram :", entry["instagram"])
            if os.environ.get("FACEBOOK_PAGE_TOKEN"):
                import facebook
                try:
                    entry["facebook"] = facebook.post_reel(out, text, cover=info.get("cover"))
                except Exception as e:
                    entry["facebook"] = {"error": str(e)}
                print("  Facebook :", entry["facebook"])
            if t.get("redo"):
                entry["replaced"] = replace_old(posted.get(info["cfilm"], {}), entry)
                print("  Ancienne version :", entry["replaced"])
                REDO.write_text(json.dumps([c for c in load(REDO, []) if c != info["cfilm"]]))
            posted[info["cfilm"]] = entry
            STATE.write_text(json.dumps(posted, ensure_ascii=False, indent=2))
            seen.add(t["cmedia"])
            SEEN.write_text(json.dumps(sorted(seen)))
    if failed and not done:
        sys.exit("Aucune vidéo fabriquée : " + ", ".join(failed))


if __name__ == "__main__":
    main()
