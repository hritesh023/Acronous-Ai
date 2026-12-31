allprojects {
    repositories {
        google()
        mavenCentral()
    }
}

val newBuildDir: Directory =
    rootProject.layout.buildDirectory
        .dir("../../build")
        .get()
rootProject.layout.buildDirectory.value(newBuildDir)

subprojects {
    val newSubprojectBuildDir: Directory = newBuildDir.dir(project.name)
    project.layout.buildDirectory.value(newSubprojectBuildDir)
}
subprojects {
    project.evaluationDependsOn(":app")
}

// AGP 9.3.1's release-vital lint crashes on generated plugin sources
// (e.g. camera_android_camerax AnalyzerProxyApi.java: NoSuchMethodError in
// JavaDocParser.parseDataItem), failing clean CI builds. Lint is not part of
// the release artifact, so skip lint tasks for the app and all plugins.
subprojects {
    tasks.configureEach {
        if (name.startsWith("lint") || name.contains("LintVital")) {
            enabled = false
        }
    }
}

tasks.register<Delete>("clean") {
    delete(rootProject.layout.buildDirectory)
}
