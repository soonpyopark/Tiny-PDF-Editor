/**
 * Windows 시스템 인쇄 창은 webContents.print 의 pageRanges 와 deviceName 을
 * 화면에 반영하지 않는다. 창이 뜬 뒤 프린터를 고르고, 이어서 쪽 범위를 넣는다.
 * 프린터를 바꾸면 쪽 범위가 초기화될 수 있어 프린터를 먼저 맞춘다.
 */
import { spawn } from 'node:child_process';

/**
 * @param {{ from: number, to: number }[] | null | undefined} pageRanges 0 기반, 끝 포함
 * @returns {string}
 */
export function formatPrintRangeText(pageRanges) {
  if (!Array.isArray(pageRanges) || pageRanges.length === 0) return '';
  return pageRanges
    .map((range) => {
      const from = Number(range?.from) + 1;
      const to = Number(range?.to) + 1;
      if (!Number.isInteger(from) || !Number.isInteger(to) || from < 1 || to < from) return '';
      return from === to ? String(from) : `${from}-${to}`;
    })
    .filter(Boolean)
    .join(',');
}

/**
 * @param {{ rangeText?: string, printerName?: string, printerDisplayName?: string }} spec
 */
export function prefillWindowsPrintDialog(spec = {}) {
  const rangeText = String(spec.rangeText ?? '').trim();
  const printerName = String(spec.printerName ?? '').trim();
  const printerDisplayName = String(spec.printerDisplayName ?? '').trim();
  if (process.platform !== 'win32' || (!rangeText && !printerName && !printerDisplayName)) return;
  const script = `
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$range = [string]$env:TINY_PRINT_RANGE
$printerName = [string]$env:TINY_PRINT_PRINTER
$printerDisplay = [string]$env:TINY_PRINT_PRINTER_DISPLAY
if (-not $range -and -not $printerName -and -not $printerDisplay) { exit 0 }
$root = [System.Windows.Automation.AutomationElement]::RootElement
$dlgCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, 'Windows 인쇄')
$pageCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, '페이지')
$customCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, '사용자 지정 범위')
$editCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::AutomationIdProperty, 'com.microsoft.JobCustomPageRange_ValueText')
$printerCond = New-Object System.Windows.Automation.PropertyCondition([System.Windows.Automation.AutomationElement]::NameProperty, '프린터')

function Get-SelectedName($combo) {
  if (-not $combo) { return '' }
  try {
    return (($combo.GetCurrentPattern([System.Windows.Automation.SelectionPattern]::Pattern).Current.GetSelection() | ForEach-Object { $_.Current.Name }) -join ',')
  } catch {
    return ''
  }
}

function Test-PrinterName([string]$actual) {
  if (-not $actual) { return $false }
  if ($printerName -and $actual -eq $printerName) { return $true }
  if ($printerDisplay -and $actual -eq $printerDisplay) { return $true }
  if ($printerDisplay -and $actual.StartsWith($printerDisplay)) { return $true }
  if ($printerName -and $actual.StartsWith($printerName)) { return $true }
  return $false
}

function Find-PrinterItem($combo) {
  $names = @()
  if ($printerDisplay) { $names += $printerDisplay }
  if ($printerName -and $printerName -ne $printerDisplay) { $names += $printerName }
  $scopes = @($combo, $root)
  foreach ($scope in $scopes) {
    $items = $scope.FindAll([System.Windows.Automation.TreeScope]::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
    foreach ($wanted in $names) {
      foreach ($item in $items) {
        if ($item.Current.ControlType -ne [System.Windows.Automation.ControlType]::ListItem) { continue }
        $name = [string]$item.Current.Name
        if ($name -eq $wanted -or $name.StartsWith($wanted)) { return $item }
      }
    }
  }
  return $null
}

for ($i = 0; $i -lt 40; $i++) {
  $dlg = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $dlgCond)
  if (-not $dlg) {
    Start-Sleep -Milliseconds 200
    continue
  }

  $printerReady = -not ($printerName -or $printerDisplay)
  if (-not $printerReady) {
    $printerCombo = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $printerCond)
    if ($printerCombo -and (Test-PrinterName (Get-SelectedName $printerCombo))) {
      $printerReady = $true
    } elseif ($printerCombo) {
      $expand = $printerCombo.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
      $expand.Expand()
      Start-Sleep -Milliseconds 200
      $item = Find-PrinterItem $printerCombo
      if ($item) {
        $item.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
        Start-Sleep -Milliseconds 400
        $dlg = $root.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $dlgCond)
        $printerCombo = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $printerCond)
        if ($printerCombo -and (Test-PrinterName (Get-SelectedName $printerCombo))) { $printerReady = $true }
      }
    }
  }

  $rangeReady = -not $range
  if ($printerReady -and -not $rangeReady -and $dlg) {
    $combo = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $pageCond)
    if ($combo) {
      $expand = $combo.GetCurrentPattern([System.Windows.Automation.ExpandCollapsePattern]::Pattern)
      $expand.Expand()
      Start-Sleep -Milliseconds 150
      $item = $combo.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $customCond)
      if ($item) {
        $item.GetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern).Select()
        Start-Sleep -Milliseconds 150
        $edit = $dlg.FindFirst([System.Windows.Automation.TreeScope]::Descendants, $editCond)
        if ($edit) {
          $edit.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).SetValue($range)
          $current = $edit.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value
          if ($current -eq $range) { $rangeReady = $true }
        }
      }
    }
  }

  if ($printerReady -and $rangeReady) { exit 0 }
  Start-Sleep -Milliseconds 200
}
`;
  const child = spawn('powershell.exe', ['-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', script], {
    windowsHide: true,
    stdio: 'ignore',
    env: {
      ...process.env,
      TINY_PRINT_RANGE: rangeText,
      TINY_PRINT_PRINTER: printerName,
      TINY_PRINT_PRINTER_DISPLAY: printerDisplayName || printerName,
    },
  });
  child.unref();
}
