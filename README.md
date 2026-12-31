# Projector

Keeps Plex and Letterboxd in step. Movies you finish on Plex go in your Letterboxd diary after a quick check from you, and your Letterboxd ratings and reviews come back to Plex.

Free and open source. Runs in Docker, and was built for a Synology NAS.

- **Plex to Letterboxd.** Finished movies from Tautulli collect in a list. Leave out any that weren't yours, send the batch, and it uploads on its own.
- **Letterboxd to Plex.** New star ratings and reviews are copied every six hours.
- **Made for shared TVs.** You see the device and time of each play. Mark the devices only you use, and those skip the list.
- **Made to be left alone.** One reminder every two weeks if something is waiting, and an alert if something stays broken.

## Install

You need Docker, [Tautulli](https://tautulli.com), and a public Letterboxd profile.

```sh
git clone https://github.com/theprinceofspace/projector.git
cd projector
docker compose up -d --build
```

On Synology, copy the folder to `/volume1/docker/projector`, including the empty `data` and `browser` folders, and create the project in Container Manager.

Open `http://<your-server>:7979` and choose a password. There is no `.env` file to fill in; copy `.env.example` only if you need different ports. In Settings:

1. **Connect Tautulli and Plex**, and enter your Letterboxd username.
2. **Set "Ignore plays before"** to how far back you want to go.
3. **Open the NAS browser** with the name and password shown there, and sign in to Letterboxd there. Close the tab when you're done; the browser keeps running.
4. **Upload your Letterboxd export** before you review anything.

## The first run

You may start with hundreds of films. Your Letterboxd export removes the ones already in your diary and marks the ones you logged some other time. Then filter by device and leave out a whole group at once, such as everything on a shared TV or everything logged another time. Send the rest with one button. You can undo that.

Large batches upload 50 at a time, every half hour.

## How the upload works

Letterboxd has no public way to add diary entries, so the `browser` container runs an ordinary Chromium that you sign in to yourself. A small extension opens Letterboxd's own import page in it, submits the films you sent, and closes the page. Projector never sees your Letterboxd password.

If Letterboxd asks you to sign in again or prove you are human, the upload stops and you get an alert. It does not try to get past the check. Open the browser from Settings, deal with it, and uploads carry on.

**Letterboxd's terms restrict automated tools.** This only adds your own films to your own diary, but whether to use it is your call. To go without, turn off uploads in Settings, remove the `browser` service, and import the file by hand.

## Good to know

- **Films without a TMDB or IMDb id** are left for you to import by hand, so nothing is matched wrongly.
- **Skipped plays never count** toward the Rewatch box.
- **Nothing old is posted to Plex.** Ratings and reviews from before setup stay put until you press *Copy to Plex* on the Activity page.
- **Your Plex edits win.** Each Letterboxd value is written once. A rating you later change in Plex stays, and a review you wrote in Plex is never replaced.
- **Plex reviews use an undocumented Plex service.** If Plex changes it, reviews show as failed on the Activity page and everything else keeps working.
- **Importing twice is safe.** Letterboxd updates an entry with the same film and date instead of adding another.
- **If you close the window** inside the NAS browser, restart the `projector-browser` container.

## Security

Both passwords can be changed in Settings. If you forget Projector's, run `docker exec projector python -m app.reset_password` and open it right away to choose a new one.

Keep both ports on your home network. The browser is signed in to your Letterboxd account, so anyone with its password can use it. `data/projector.db` holds your Plex token and Tautulli key, and `data/browser/password` holds the browser password.

## Tests

```sh
pip install -r requirements.txt -r requirements-dev.txt && python -m pytest
```

The rules for reading watch history were informed by [plex-tautulli-letterboxd](https://github.com/pete-builds/plex-tautulli-letterboxd) (MIT). See [ai-declaration.md](ai-declaration.md) for how this was built. Not affiliated with Letterboxd, Plex or Tautulli.
