import QtQuick 2.15
import QtQuick.Controls 2.15 as QQC2
import QtQuick.Layouts 1.15
import org.kde.kirigami 2.20 as Kirigami

Kirigami.FormLayout {
    property alias cfg_Url: urlField.text

    QQC2.TextField {
        id: urlField
        Kirigami.FormData.label: i18n("Dashboard URL:")
        Layout.minimumWidth: Kirigami.Units.gridUnit * 18
    }
    QQC2.Label {
        text: i18n("Served by the cyberhud user service (systemctl --user status cyberhud).")
        opacity: 0.7
    }
}
