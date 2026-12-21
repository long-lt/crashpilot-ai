from app.browser.extractor import CrashlyticsExtractor


class DummyPage:
    pass


def test_parse_stack_frames_flutter():
    extractor = CrashlyticsExtractor(DummyPage())
    raw_trace = """
#0      _MyHomePageState._incrementCounter (package:my_cool_app/main.dart:45:7)
#1      _InkResponseState.handleTap (package:flutter/src/material/ink_well.dart:1005:21)
#2      GestureRecognizer.invokeCallback (package:flutter/src/gestures/recognizer.dart:253:24)
"""
    frames = extractor._parse_stack_frames(raw_trace)
    assert len(frames) == 3

    f0 = frames[0]
    assert f0.index == 0
    assert f0.symbol_name == "_MyHomePageState._incrementCounter"
    assert f0.file_path == "package:my_cool_app/main.dart"
    assert f0.line_number == 45
    assert f0.is_app_code is True  # App code!

    f1 = frames[1]
    assert f1.file_path == "package:flutter/src/material/ink_well.dart"
    assert f1.is_app_code is False  # Framework code


def test_parse_stack_frames_java_android():
    extractor = CrashlyticsExtractor(DummyPage())
    raw_trace = """
java.lang.NullPointerException: Attempt to invoke virtual method on a null object reference
    at com.example.app.MainActivity.onCreate(MainActivity.java:32)
    at android.app.Activity.performCreate(Activity.java:8000)
"""
    frames = extractor._parse_stack_frames(raw_trace)
    assert len(frames) >= 2

    # Find MainActivity frame
    app_frame = next(f for f in frames if f.file_path == "MainActivity.java")
    assert app_frame.line_number == 32
    assert app_frame.is_app_code is True

    sys_frame = next(f for f in frames if f.file_path == "Activity.java")
    assert sys_frame.is_app_code is False


def test_parse_numbers():
    extractor = CrashlyticsExtractor(DummyPage())
    assert extractor._parse_number("120") == 120
    assert extractor._parse_number("1.5k") == 1500
    assert extractor._parse_number("2K") == 2000
    assert extractor._parse_number("1M") == 1000000
    assert extractor._parse_number("invalid") == 0
