import 'package:flutter/material.dart';
import '../constants/app_constants.dart';

/// Single source of truth for Acronous AI's light and dark themes.
/// Calm neutral surfaces + one violet accent, tuned for long reading sessions.
class AppTheme {
  AppTheme._();

  static const Color accent = Color(0xFF6C5CE7);
  static const Color accentDark = Color(0xFFA99AFF);

  static ThemeData _base(Brightness brightness) {
    final isDark = brightness == Brightness.dark;
    final scheme = ColorScheme.fromSeed(
      seedColor: accent,
      brightness: brightness,
      surfaceTint: Colors.transparent,
    ).copyWith(
      primary: isDark ? accentDark : const Color(0xFF5B4BD6),
      onPrimary: isDark ? const Color(0xFF1C1446) : Colors.white,
      primaryContainer: isDark ? const Color(0xFF312862) : const Color(0xFFECE9FF),
      onPrimaryContainer: isDark ? const Color(0xFFE3DEFF) : const Color(0xFF2A1E74),
      secondary: isDark ? const Color(0xFFB9AEFF) : const Color(0xFF6D28D9),
      surface: isDark ? const Color(0xFF1C1C20) : Colors.white,
      surfaceContainerLowest: isDark ? const Color(0xFF131316) : Colors.white,
      surfaceContainerLow: isDark ? const Color(0xFF1A1A1E) : const Color(0xFFF8F7F5),
      surfaceContainer: isDark ? const Color(0xFF202024) : const Color(0xFFF2F1EE),
      surfaceContainerHigh: isDark ? const Color(0xFF26262B) : const Color(0xFFECEBE7),
      surfaceContainerHighest: isDark ? const Color(0xFF2C2C32) : const Color(0xFFE6E4DF),
      onSurface: isDark ? const Color(0xFFECECF0) : const Color(0xFF18181C),
      onSurfaceVariant: isDark ? const Color(0xFFA3A3B2) : const Color(0xFF5F5F6D),
      outline: isDark ? const Color(0xFF45454E) : const Color(0xFFC9C7C0),
      outlineVariant: isDark ? const Color(0xFF33333B) : const Color(0xFFE2E0DA),
      error: isDark ? const Color(0xFFFF7B7B) : const Color(0xFFDC2626),
    );

    final canvas = isDark ? const Color(0xFF141416) : const Color(0xFFFAF9F7);
    final textStyle = TextStyle(color: scheme.onSurface);

    return ThemeData(
      useMaterial3: true,
      brightness: brightness,
      colorScheme: scheme,
      scaffoldBackgroundColor: canvas,
      canvasColor: canvas,
      dividerColor: scheme.outlineVariant,
      textTheme: TextTheme(
        displaySmall: textStyle.copyWith(fontSize: 30, fontWeight: FontWeight.w600, letterSpacing: -0.5),
        headlineSmall: textStyle.copyWith(fontSize: 24, fontWeight: FontWeight.w600, letterSpacing: -0.3),
        titleLarge: textStyle.copyWith(fontSize: 20, fontWeight: FontWeight.w600),
        titleMedium: textStyle.copyWith(fontSize: 15, fontWeight: FontWeight.w600),
        titleSmall: textStyle.copyWith(fontSize: 13.5, fontWeight: FontWeight.w600),
        bodyLarge: textStyle.copyWith(fontSize: 15, height: 1.6),
        bodyMedium: textStyle.copyWith(fontSize: 14, height: 1.55),
        bodySmall: TextStyle(color: scheme.onSurfaceVariant, fontSize: 12, height: 1.4),
        labelLarge: textStyle.copyWith(fontSize: 13.5, fontWeight: FontWeight.w600),
        labelMedium: TextStyle(color: scheme.onSurfaceVariant, fontSize: 12, fontWeight: FontWeight.w500),
        labelSmall: TextStyle(color: scheme.onSurfaceVariant, fontSize: 11, fontWeight: FontWeight.w500),
      ),
      appBarTheme: AppBarTheme(
        centerTitle: true,
        elevation: 0,
        scrolledUnderElevation: 0,
        backgroundColor: canvas,
        foregroundColor: scheme.onSurface,
      ),
      cardTheme: CardThemeData(
        elevation: 0,
        color: scheme.surfaceContainerLow,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(AppDimens.cardRadius),
          side: BorderSide(color: scheme.outlineVariant),
        ),
      ),
      bottomSheetTheme: BottomSheetThemeData(
        backgroundColor: scheme.surfaceContainerLowest,
        shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(top: Radius.circular(AppDimens.sheetRadius)),
        ),
      ),
      drawerTheme: DrawerThemeData(
        backgroundColor: scheme.surfaceContainerLow,
        surfaceTintColor: Colors.transparent,
        shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.horizontal(right: Radius.circular(AppDimens.paddingXL + 4)),
        ),
      ),
      dividerTheme: DividerThemeData(color: scheme.outlineVariant, thickness: 1, space: 1),
      iconTheme: IconThemeData(color: scheme.onSurfaceVariant, size: 20),
      filledButtonTheme: FilledButtonThemeData(
        style: FilledButton.styleFrom(
          minimumSize: const Size(0, 44),
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
        ),
      ),
      outlinedButtonTheme: OutlinedButtonThemeData(
        style: OutlinedButton.styleFrom(
          minimumSize: const Size(0, 44),
          shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(12)),
        ),
      ),
      chipTheme: ChipThemeData(
        backgroundColor: scheme.surfaceContainerHigh,
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(18)),
        labelStyle: const TextStyle(fontSize: AppDimens.fontSizeMD + 0.5),
      ),
      inputDecorationTheme: InputDecorationTheme(
        filled: true,
        fillColor: scheme.surfaceContainerLow,
        hintStyle: TextStyle(color: scheme.onSurfaceVariant.withValues(alpha: 0.75)),
        border: OutlineInputBorder(
          borderRadius: BorderRadius.circular(12),
          borderSide: BorderSide(color: scheme.outlineVariant),
        ),
        enabledBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(12),
          borderSide: BorderSide(color: scheme.outlineVariant),
        ),
        focusedBorder: OutlineInputBorder(
          borderRadius: BorderRadius.circular(12),
          borderSide: BorderSide(color: scheme.primary, width: 1.5),
        ),
      ),
      snackBarTheme: SnackBarThemeData(
        behavior: SnackBarBehavior.floating,
        backgroundColor: isDark ? scheme.surfaceContainerHigh : const Color(0xFF26262C),
        contentTextStyle: const TextStyle(color: Colors.white, fontSize: 13),
        shape: RoundedRectangleBorder(borderRadius: BorderRadius.circular(10)),
      ),
      tooltipTheme: TooltipThemeData(
        decoration: BoxDecoration(
          color: isDark ? scheme.surfaceContainerHigh : const Color(0xFF2A2A30),
          borderRadius: BorderRadius.circular(8),
        ),
        textStyle: const TextStyle(color: Colors.white, fontSize: 12),
      ),
    );
  }

  static final ThemeData light = _base(Brightness.light);
  static final ThemeData dark = _base(Brightness.dark);
}
