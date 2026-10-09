// CyberHUD wallpaper: a WebEngineView showing the dashboard served by the
// cyberhud backend on 127.0.0.1. Plasma creates one instance per screen.
import QtQuick 2.15
import QtWebEngine 1.10

Item {
    id: root

    readonly property string hudUrl: wallpaper.configuration.Url || "http://127.0.0.1:47800/"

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
