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
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no

[Messages]
ErrorRenamingTemp=Setup could not rename a file. Close MulimgViewer and check the destination permissions and security software logs before retrying. Do not skip runtime files.%n
ErrorReplacingExistingFile=Setup could not replace a file. Close both MulimgViewer windows and check the destination permissions and security software logs before retrying.%n

[Code]
function NewTempFile(Dir, Prefix: String; Unique: Cardinal; Buffer: String): Cardinal;
  external 'GetTempFileNameW@kernel32.dll stdcall';

function CheckDirectory(Dir: String): String;
var
  Probe: String;
begin
  Result := '';
  if not DirExists(Dir) then Exit;
  { Use a unique, empty file. Never touch an installed file during preflight. }
  SetLength(Probe, 260);
  if NewTempFile(Dir, 'miv', 0, Probe) <> 0 then begin
    SetLength(Probe, Pos(#0, Probe) - 1);
    if RenameFile(Probe, Probe + '.check') then begin
      DeleteFile(Probe + '.check');
      Exit;
    end;
    DeleteFile(Probe);
  end;
  Result := 'Setup cannot create or rename files in ' + Dir + '.' + #13#10 +
    'Check write permissions or choose a folder under your user profile.';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Dir, Parent: String;
begin
  Dir := ExpandConstant('{app}');
  while not DirExists(Dir) do begin
    Parent := ExtractFileDir(Dir);
    if (Parent = '') or (Parent = Dir) then begin
      Result := 'Setup cannot access ' + Dir;
      Exit;
    end;
    Dir := Parent;
  end;
  Result := CheckDirectory(Dir);
  if Result = '' then
    Result := CheckDirectory(ExpandConstant('{app}\_internal'));
end;

[Files]
; Process VC runtime DLLs first. Compare equal versions by content and keep newer runtimes.
Source: "{#SourceDir}\_internal\*140*.dll"; DestDir: "{app}\_internal"; Flags: replacesameversion
Source: "{#SourceDir}\*"; DestDir: "{app}"; Excludes: "\_internal\*140*.dll"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\MulimgViewer (Desktop)"; Filename: "{app}\MulimgViewer.exe"
Name: "{group}\MulimgViewer (Web)"; Filename: "{app}\MulimgViewer-Web.exe"
Name: "{group}\Uninstall"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\MulimgViewer.exe"; Description: "Open MulimgViewer"; Flags: nowait postinstall skipifsilent
