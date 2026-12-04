; The installer consumes the exact extracted archive that passed both smoke checks.
[Setup]
AppId={{35B65377-7D63-49E2-B461-3CAB45C4966C}
AppName=MulimgViewer Preview
AppVersion={#AppVersion}
AppPublisher=nachifur
AppPublisherURL=https://github.com/nachifur/MulimgViewer
DefaultDirName={localappdata}\Programs\MulimgViewer Preview
DefaultGroupName=MulimgViewer Preview
PrivilegesRequired=lowest
MinVersion=10.0
SetupLogging=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#OutputDir}
OutputBaseFilename={#OutputName}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\MulimgViewer.exe
LicenseFile={#SourceDir}\LICENSE
CloseApplications=yes

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\MulimgViewer (Desktop)"; Filename: "{app}\MulimgViewer.exe"
Name: "{group}\MulimgViewer (Web)"; Filename: "{app}\MulimgViewer-Web.exe"
Name: "{group}\Uninstall"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\MulimgViewer.exe"; Description: "Open MulimgViewer"; Flags: nowait postinstall skipifsilent
