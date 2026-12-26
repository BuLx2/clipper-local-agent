import webview

WINDOW_TITLE = "Agent Village"
VILLAGE_URL = "http://localhost:5173/village.html"

if __name__ == "__main__":
    webview.create_window(
        WINDOW_TITLE,
        VILLAGE_URL,
        width=980,
        height=720,
        resizable=True,
        min_size=(700, 500),
    )
    webview.start()