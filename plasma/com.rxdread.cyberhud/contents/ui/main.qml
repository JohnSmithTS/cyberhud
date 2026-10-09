// CyberHUD wallpaper: a WebEngineView showing the dashboard served by the
// cyberhud backend on 127.0.0.1. Plasma creates one instance per screen.
import QtQuick 2.15
import QtQuick.Window 2.15
import QtWebEngine 1.10

Item {
    id: root

    // The page is told which screen it is on (in X11 pixels), so a fullscreen window on
    // another monitor doesn't pause it.
    readonly property string baseUrl: wallpaper.configuration.Url || "http://127.0.0.1:47800/"
    readonly property real dpr: Screen.devicePixelRatio || 1
    readonly property string hudUrl: baseUrl + (baseUrl.indexOf("?") < 0 ? "?" : "&") + "screen=" +
        [Screen.virtualX, Screen.virtualY, Screen.width, Screen.height].map(v => Math.round(v * dpr)).join(",")

    // Shown until the page paints, and if the backend is down.
    Rectangle {
        anchors.fill: parent
        color: "#05010a"
    }

    WebEngineView {
        id: view
        anchors.fill: parent
        backgroundColor: "#05010a"
        url: root.hudUrl
        // Wallpaper is display-only: let clicks fall through to the desktop.
        enabled: false

        settings.javascriptCanOpenWindows: false
        settings.showScrollBars: false
        settings.focusOnNavigationEnabled: false
        settings.playbackRequiresUserGesture: true
        settings.pluginsEnabled: false

        onLoadingChanged: {
            if (loadRequest.status === WebEngineView.LoadFailedStatus) {
                retry.restart();
            }
        }
        onRenderProcessTerminated: retry.restart()
    }

    // Backend not up yet (e.g. right after login) or crashed: try again.
    Timer {
        id: retry
        interval: 5000
        onTriggered: {
            view.url = root.hudUrl;
            view.reload();
        }
    }
}
