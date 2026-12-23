# bilibili-downloader

A private web page: sign in, paste a Bilibili link, save the video as MP4.

Set `APP_USERNAME` and `APP_PASSWORD` to enable sign-in.

- Without a Bilibili account, Bilibili only serves lower resolutions (usually up to 480p).
- Some videos are blocked outside mainland China.
- Multi-part videos download one part; add `?p=2` to the link to pick another.
- Files are deleted an hour after they finish, and on every restart.

Run locally:

    pip install -r requirements.txt    # ffmpeg must be installed
    APP_USERNAME=me APP_PASSWORD=secret gunicorn --workers 1 --threads 8 -b 127.0.0.1:8080 app:app
