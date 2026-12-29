# LRT Opus ▶️ Spotify Playlist Sync

Keep a public Spotify playlist in lockstep with the **last 3 days** of LRT Opus songs.

## Setup

Register `http://127.0.0.1:8888/callback` as a Spotify redirect URI. Copy
`.env.example` to `.env`, set the Spotify app credentials and public playlist
IDs, and restrict the file to its owner. The DnB playlist is optional.

```bash
chmod 600 .env
docker volume create opus_cache
docker build -t opus-spotify-sync:latest .
```

## Authorize or renew access on DietPi

From the computer where you use Spotify, replace `HOST` with the DietPi address
and run the following command. Leave it open during sign-in.

```bash
ssh -t -L 127.0.0.1:8888:127.0.0.1:8888 dietpi@HOST \
  'sudo docker run --rm --network host --env-file /opt/opus-sync/.env -v opus_cache:/data opus-spotify-sync:latest authorize'
```

Open [the sign-in page](http://127.0.0.1:8888/start) on that computer within
15 minutes. Choose the owner of the playlists and approve public playlist
editing. The helper exits after saving credentials in `/data/.token-cache`.
Keep this volume across builds. Never share the callback URL or token file.

Spotify's [refresh tokens expire after 180 days](https://developer.spotify.com/personal/documentation/web-api/concepts/refresh-tokens).
Repeat the authorization step before then or if the service reports
`invalid_grant`. Hourly access-token refreshes happen automatically.
An old `SPOTIPY_REFRESH_TOKEN` in the environment is used only if there is
no cached token. Remove it once authorization succeeds.

## Run on the Docker host

The preview updates the local lookup cache and reports the planned changes
without editing either playlist. The regular job appends missing tracks
before cleanup. It skips both playlists if no songs match.

```bash
docker run --rm --env-file .env -v opus_cache:/data opus-spotify-sync:latest --dry-run
docker run --rm --env-file .env -v opus_cache:/data opus-spotify-sync:latest
```

On DietPi, use `sudo systemctl start opus-spotify-sync.service` to run the
installed job. Check `sudo journalctl -u opus-spotify-sync.service -n 20`
and `sudo systemctl list-timers opus-spotify-sync.timer` for the result and
next scheduled run. Avoid overlapping runs.

## Testing

The project includes a comprehensive test suite that covers all major components:

- Record parsing
- Database operations
- Spotify API interactions
- LRT Opus API interaction
- DNB detection logic
- Playlist management
- Main program flow

### Running the tests

#### Locally

1. Install the test dependencies:
   ```bash
   pip install -r requirements-dev.txt
   ```

2. Run all tests:
   ```bash
   python run_tests.py
   ```

   Or using pytest directly:
   ```bash
   pytest -v tests/
   ```

3. Run specific test files:
   ```bash
   pytest -v tests/test_parsing.py
   pytest -v tests/test_database.py
   pytest -v tests/test_spotify.py
   pytest -v tests/test_opus_api.py
   pytest -v tests/test_main.py
   ```

4. Run with coverage report:
   ```bash
   pytest --cov=opus_sync tests/
   ```

#### Using Docker

You can also run the tests inside a Docker container:

1. Build the Docker image:
   ```bash
   docker build -t opus-spotify-sync:latest .
   ```

2. Run the tests in the container:
   ```bash
   docker run --rm --env-file .env.test opus-spotify-sync:latest test
   ```

   The tests will exit immediately on the first failure and show the error trace. 
