; Inno Setup script for the Bibliobot Windows installer. The build passes the
; version: iscc /DAppVersion=1.1.0 installer\windows.iss
; Installs for the current user only (no administrator prompt), so updates can
; replace it quietly.
#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

[Setup]
AppId={{6E4D2C1A-8B7F-4E2B-9C3D-B1B10B07D35C}
AppName=Bibliobot
AppVersion={#AppVersion}
AppPublisher=akamarkman
AppPublisherURL=https://akamarkman.github.io/bibliobot-desktop/
DefaultDirName={localappdata}\Programs\Bibliobot
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
OutputDir=..\dist
OutputBaseFilename=Bibliobot-{#AppVersion}-windows-setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\Bibliobot.exe
Compression=lzma2/ultra64
SolidCompression=yes
CloseApplications=force
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Put a Bibliobot icon on the desktop"; Flags: unchecked

[Files]
Source: "..\dist\Bibliobot\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[InstallDelete]
; Files from an older version are removed so nothing stale is left behind.
Type: filesandordirs; Name: "{app}\_internal"

[Icons]
Name: "{userprograms}\Bibliobot"; Filename: "{app}\Bibliobot.exe"
Name: "{userdesktop}\Bibliobot"; Filename: "{app}\Bibliobot.exe"; Tasks: desktopicon

[Run]
; No skipifsilent: after a quiet update the app starts again by itself.
Filename: "{app}\Bibliobot.exe"; Description: "Open Bibliobot"; Flags: nowait postinstall
