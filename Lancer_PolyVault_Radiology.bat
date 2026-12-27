@echo off
title PolyVault Radiology — Imagerie Medicale 3D
cd /d "%~dp0"
where pythonw >nul 2>&1
if %errorlevel%==0 (
  start "" pythonw "%~dp0PolyVaultRadiology.pyw" %*
) else (
  C:\Python314\pythonw.exe "%~dp0PolyVaultRadiology.pyw" %*
)
