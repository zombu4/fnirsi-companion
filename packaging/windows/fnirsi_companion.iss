; Inno Setup script of the FNIRSI Companion installer.
;   ISCC /DAppVersion=1.2.3 /DSourceDir=<dist\fnirsi-companion> /DOutputDir=<dir> /DLicenseFile=<LICENSE> /DThirdParty=<THIRD_PARTY_LICENSES.txt> packaging\windows\fnirsi_companion.iss
; Installs the PyInstaller one-folder output (Python, PySide6 / Qt, pyqtgraph, numpy, pyserial, the OCR engine in
; _internal\ocr) for all users in Program Files (administrator rights, asked by Windows), with a Start menu entry and
; an optional desktop icon.  The program writes nothing into its folder: settings, cache and recordings are per user
; (fnirsi_companion/core/paths.py).  Without administrator rights, "/CURRENTUSER" on the command line installs for the
; current user only (%LOCALAPPDATA%\Programs).
;
; Uninstall: everything [Files] installed is removed, then the program folder when it is empty ([UninstallDelete]).
; After that ([Code], only when the uninstall is not silent; a silent uninstall keeps all user data) two questions,
; each answered No unless the user clicks Yes:
;  1. "Also remove the program's settings and cache?": deletes the settings folder ({userappdata}\FNIRSI Companion) and
;     the cache folder ({localappdata}\FNIRSI Companion), the program's own folders, never chosen by the user.
;  2. "Also remove your recordings, calibration sessions, reference profiles and the backups of your meters'
;     calibration?": the user may have chosen these folders in Preferences, so a folder is never deleted as a whole;
;     only the entries the program names itself are deleted, then the folder if that left it empty:
;       backups        sub-folders LC1020E-<UID> and 2C53T-<UID> (devices/lc1020e.py and c2c53t.py backup_dir; <UID>
;                      is the chip UID in upper-case hexadecimal digits, devices/base.py Info.uid_hex)
;       recordings     <P>_*.csv and <P>-trend_*.csv, P = LC1020E, 2C53T or FNIRSI (core/record.py _new_path and
;                      export_csv, the prefix from ui/main_window.py file_prefix)
;       calibrations   sub-folders LC1020E-<UID>
;       references     dmmcheck-*.json, own-*.json, none-*.json
;     Everything else stays, and the last message lists the folders that are not empty.
; Where the folders are: the program writes data_folders.txt into its settings folder, one line per folder in use,
; "<kind><TAB><folder>" with kind config, cache, backups, recordings, calibrations or references.  A line without a TAB,
; or with another kind, is taken as a folder of unknown kind and gets every pattern of question 2 (never a whole-folder
; delete); a config or cache line is used for question 1 only when the folder's own name is "FNIRSI Companion".
; Always added: the default folders under <USERPROFILE>\Documents\FNIRSI Companion (or <USERPROFILE>\FNIRSI Companion
; when there is no Documents folder), as core/paths.py documents_dir names them.  The file is read before question 1
; can delete it.  Inno Setup's "user" constants and the environment belong to the user running the uninstaller (Inno
; Setup help, Constants: "The "user" constants refer to the profile of the user running Setup"), so an uninstall
; elevated with another administrator's credentials looks in that administrator's profile.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif
#ifndef SourceDir
  #error SourceDir (the PyInstaller folder dist\fnirsi-companion) is required
#endif
#ifndef OutputDir
  #define OutputDir "."
#endif
#ifndef LicenseFile
  #error LicenseFile (the project LICENSE) is required
#endif
#ifndef ThirdParty
  #error ThirdParty (THIRD_PARTY_LICENSES.txt) is required
#endif

[Setup]
AppId={{5435C065-5BC7-477C-B270-3CA68AD392EF}
AppName=FNIRSI Companion
AppVersion={#AppVersion}
AppPublisher=zombu4
AppPublisherURL=https://github.com/zombu4/fnirsi-companion
DefaultDirName={autopf}\FNIRSI Companion
DefaultGroupName=FNIRSI Companion
PrivilegesRequired=admin
PrivilegesRequiredOverridesAllowed=commandline
LicenseFile={#LicenseFile}
OutputDir={#OutputDir}
OutputBaseFilename=FNIRSI-Companion-{#AppVersion}-windows-x64
Compression=lzma2
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
UninstallDisplayName=FNIRSI Companion
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Create a desktop icon"; GroupDescription: "Additional icons:"

[Files]
Source: "{#SourceDir}\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#ThirdParty}"; DestDir: "{app}"; DestName: "THIRD_PARTY_LICENSES.txt"; Flags: ignoreversion

[Icons]
Name: "{group}\FNIRSI Companion"; Filename: "{app}\fnirsi-companion.exe"; WorkingDir: "{app}"
Name: "{autodesktop}\FNIRSI Companion"; Filename: "{app}\fnirsi-companion.exe"; WorkingDir: "{app}"; Tasks: desktopicon
Name: "{group}\Uninstall FNIRSI Companion"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\fnirsi-companion.exe"; Description: "Start the FNIRSI Companion now"; Flags: postinstall nowait skipifsilent

[UninstallDelete]
Type: dirifempty; Name: "{app}"

[Code]
const
  AppFolder = 'FNIRSI Companion';
  UidDigits = '0123456789ABCDEF';

var
  OwnFolders: TArrayOfString;     { question 1: settings and cache folders }
  Kinds, Folders: TArrayOfString; { question 2: user-data folders and their kind ('' = unknown) }
  DocBase: String;                { <documents>\FNIRSI Companion, removed at the end when empty }
  Failed: String;                 { entries that could not be deleted, for the last message }

{ The folder without a trailing backslash and surrounding blanks. }
function CleanPath(const Folder: String): String;
begin
  Result := RemoveBackslashUnlessRoot(Trim(Folder));
end;

procedure AddOwn(const Folder: String);
var
  I, N: Integer;
  F: String;
begin
  F := CleanPath(Folder);
  if F = '' then Exit;
  N := GetArrayLength(OwnFolders);
  for I := 0 to N - 1 do
    if CompareText(OwnFolders[I], F) = 0 then Exit;
  SetArrayLength(OwnFolders, N + 1);
  OwnFolders[N] := F;
end;

procedure AddFolder(const Kind, Folder: String);
var
  I, N: Integer;
  F: String;
begin
  F := CleanPath(Folder);
  if F = '' then Exit;
  N := GetArrayLength(Folders);
  for I := 0 to N - 1 do
    if (CompareText(Folders[I], F) = 0) and (Kinds[I] = Kind) then Exit;
  SetArrayLength(Folders, N + 1);
  SetArrayLength(Kinds, N + 1);
  Folders[N] := F;
  Kinds[N] := Kind;
end;

{ Reads data_folders.txt (before anything is deleted) and adds the default folders. }
procedure LoadFolders;
var
  Lines: TArrayOfString;
  I, P: Integer;
  Kind, Folder, Home, Docs: String;
begin
  AddOwn(ExpandConstant('{userappdata}\') + AppFolder);
  AddOwn(ExpandConstant('{localappdata}\') + AppFolder);
  if LoadStringsFromFile(ExpandConstant('{userappdata}\') + AppFolder + '\data_folders.txt', Lines) then
    for I := 0 to GetArrayLength(Lines) - 1 do begin
      P := Pos(#9, Lines[I]);
      if P = 0 then
        AddFolder('', Lines[I])
      else begin
        Kind := LowerCase(Trim(Copy(Lines[I], 1, P - 1)));
        Folder := Copy(Lines[I], P + 1, Length(Lines[I]));
        { config / cache lines: only the two default folders above are removed whole (a --config-dir folder is not) }
        if (Kind = 'config') or (Kind = 'cache') then
          Continue
        else if (Kind = 'backups') or (Kind = 'recordings') or (Kind = 'calibrations') or (Kind = 'references') then
          AddFolder(Kind, Folder)
        else
          AddFolder('', Folder);
      end;
    end;
  DocBase := '';
  Home := GetEnv('USERPROFILE');
  if Home <> '' then begin
    Docs := AddBackslash(Home) + 'Documents';
    if DirExists(Docs) then
      DocBase := Docs + '\' + AppFolder
    else
      DocBase := AddBackslash(Home) + AppFolder;
    AddFolder('backups', DocBase + '\Backups');
    AddFolder('recordings', DocBase + '\Recordings');
    AddFolder('calibrations', DocBase + '\Calibrations');
    AddFolder('references', DocBase + '\References');
  end;
end;

function NameHasPrefix(const S, Prefix: String): Boolean;
begin
  Result := Copy(S, 1, Length(Prefix)) = Prefix;
end;

function NameHasSuffix(const S, Suffix: String): Boolean;
begin
  Result := (Length(S) >= Length(Suffix)) and (Copy(S, Length(S) - Length(Suffix) + 1, Length(Suffix)) = Suffix);
end;

{ <Model>-<UID>: the UID part is not empty and holds upper-case hexadecimal digits only. }
function IsUidDir(const Name, Model: String): Boolean;
var
  I: Integer;
  Uid: String;
begin
  Result := NameHasPrefix(Name, Model + '-');
  if not Result then Exit;
  Uid := Copy(Name, Length(Model) + 2, Length(Name));
  Result := Length(Uid) > 0;
  for I := 1 to Length(Uid) do
    if Pos(Uid[I], UidDigits) = 0 then
      Result := False;
end;

function IsRecordingOf(const Name, Prefix: String): Boolean;
begin
  Result := NameHasSuffix(Name, '.csv') and (NameHasPrefix(Name, Prefix + '_') or NameHasPrefix(Name, Prefix + '-trend_'));
end;

function IsOwnEntry(const Kind, Name: String; const IsDir: Boolean): Boolean;
begin
  if IsDir then
    Result := (((Kind = 'backups') or (Kind = '')) and (IsUidDir(Name, 'LC1020E') or IsUidDir(Name, '2C53T'))) or
              ((Kind = 'calibrations') and IsUidDir(Name, 'LC1020E'))
  else
    Result := (((Kind = 'recordings') or (Kind = '')) and
               (IsRecordingOf(Name, 'LC1020E') or IsRecordingOf(Name, '2C53T') or IsRecordingOf(Name, 'FNIRSI'))) or
              (((Kind = 'references') or (Kind = '')) and NameHasSuffix(Name, '.json') and
               (NameHasPrefix(Name, 'dmmcheck-') or NameHasPrefix(Name, 'own-') or NameHasPrefix(Name, 'none-')));
end;

{ Deletes the program's own entries of one folder: the names are collected first, then deleted. }
procedure CleanFolder(const Kind, Folder: String);
var
  FindRec: TFindRec;
  Names: TArrayOfString;
  Dirs: TArrayOfString;
  I, N: Integer;
  IsDir, Ok: Boolean;
begin
  if not DirExists(Folder) then Exit;
  N := 0;
  if FindFirst(Folder + '\*', FindRec) then begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then begin
          IsDir := FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY <> 0;
          if IsOwnEntry(Kind, FindRec.Name, IsDir) then begin
            SetArrayLength(Names, N + 1);
            SetArrayLength(Dirs, N + 1);
            Names[N] := FindRec.Name;
            if IsDir then Dirs[N] := 'd' else Dirs[N] := 'f';
            N := N + 1;
          end;
        end;
      until not FindNext(FindRec);
    finally
      FindClose(FindRec);
    end;
  end;
  for I := 0 to N - 1 do begin
    if Dirs[I] = 'd' then
      Ok := DelTree(Folder + '\' + Names[I], True, True, True)
    else
      Ok := DeleteFile(Folder + '\' + Names[I]);
    if not Ok then
      Failed := Failed + #13#10 + '  ' + Folder + '\' + Names[I];
  end;
end;

{ Whether Path is Folder or lies inside it (case-insensitive, as Windows paths). }
function IsInside(const Path, Folder: String): Boolean;
var
  P, F: String;
begin
  P := Lowercase(AddBackslash(CleanPath(Path)));
  F := Lowercase(AddBackslash(CleanPath(Folder)));
  Result := Copy(P, 1, Length(F)) = F;
end;

{ Whether one of the folders of question 2 lies inside Folder (a backups folder chosen inside the settings folder). }
function HoldsUserFolder(const Folder: String): Boolean;
var
  I: Integer;
begin
  Result := False;
  for I := 0 to GetArrayLength(Folders) - 1 do
    if IsInside(Folders[I], Folder) then
      Result := True;
end;

function FolderIsEmpty(const Folder: String): Boolean;
var
  FindRec: TFindRec;
begin
  Result := True;
  if FindFirst(Folder + '\*', FindRec) then begin
    try
      repeat
        if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
          Result := False;
      until (not Result) or (not FindNext(FindRec));
    finally
      FindClose(FindRec);
    end;
  end;
end;

{ The existing folders of question 2, each once, one per line. }
function ExistingUserFolders: String;
var
  I, J: Integer;
  Seen: Boolean;
begin
  Result := '';
  for I := 0 to GetArrayLength(Folders) - 1 do begin
    Seen := False;
    for J := 0 to I - 1 do
      if CompareText(Folders[J], Folders[I]) = 0 then
        Seen := True;
    if (not Seen) and DirExists(Folders[I]) then
      Result := Result + #13#10 + '  ' + Folders[I];
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  I: Integer;
  List, Stayed, Held: String;
begin
  { nested ifs throughout: no reliance on short-circuit evaluation of "and" }
  if CurUninstallStep <> usPostUninstall then
    Exit;
  if UninstallSilent then
    Exit;
  Failed := '';
  LoadFolders;

  List := '';
  for I := 0 to GetArrayLength(OwnFolders) - 1 do
    if DirExists(OwnFolders[I]) then
      List := List + #13#10 + '  ' + OwnFolders[I];
  if List <> '' then
    if MsgBox('Also remove the program''s settings and cache?' + #13#10 + List, mbConfirmation,
              MB_YESNO or MB_DEFBUTTON2) = IDYES then begin
      Held := '';
      for I := 0 to GetArrayLength(OwnFolders) - 1 do
        if DirExists(OwnFolders[I]) then begin
          if HoldsUserFolder(OwnFolders[I]) then
            Held := Held + #13#10 + '  ' + OwnFolders[I]
          else if not DelTree(OwnFolders[I], True, True, True) then
            Failed := Failed + #13#10 + '  ' + OwnFolders[I];
        end;
      if Held <> '' then
        MsgBox('These were kept because a folder of your data is inside them:' + Held, mbInformation, MB_OK);
    end;

  List := ExistingUserFolders;
  if List <> '' then
    if MsgBox('Also remove your recordings, calibration sessions, reference profiles and the BACKUPS OF YOUR METERS'' ' +
              'CALIBRATION in:' + #13#10 + List + #13#10#13#10 +
              'The backups are the only copy of each meter''s calibration, serial and options outside the meter.' + #13#10#13#10 +
              'Only the files and folders the program created are removed; anything else in these ' +
              'folders stays.', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then begin
      for I := 0 to GetArrayLength(Folders) - 1 do
        CleanFolder(Kinds[I], Folders[I]);
      for I := 0 to GetArrayLength(Folders) - 1 do
        if DirExists(Folders[I]) then
          if FolderIsEmpty(Folders[I]) then
            RemoveDir(Folders[I]);
      if DocBase <> '' then
        if DirExists(DocBase) then
          if FolderIsEmpty(DocBase) then
            RemoveDir(DocBase);
      Stayed := ExistingUserFolders;
      if Stayed <> '' then
        MsgBox('These folders were kept because they still hold other files:' + #13#10 + Stayed, mbInformation, MB_OK);
    end;

  if Failed <> '' then
    MsgBox('These could not be removed (open in another program?):' + #13#10 + Failed, mbError, MB_OK);
end;
