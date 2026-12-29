# AI Smart Collaborative Classroom

## Overview

AI Smart Collaborative Classroom is an intelligent educational platform designed to enhance learning outcomes through AI-powered scheduling, real-time collaboration, and comprehensive learning management. The platform bridges the gap between traditional education and modern learning methodologies by providing automated study planning, task management, and interactive assessment tools for both students and faculty.

## Purpose & Objectives

This platform addresses key challenges in modern education:
- **Personalized Learning Paths**: AI algorithms generate optimized study schedules based on individual learning patterns
- **Improved Time Management**: Automated task and deadline tracking reduces student stress and improves productivity
- **Enhanced Collaboration**: Seamless classroom interaction between faculty and students
- **Data-Driven Insights**: Faculty dashboards provide progress analytics and performance metrics
- **Interactive Assessment**: Integrated quiz and revision tools support self-paced learning

## Core Features

### For Students
- **Intelligent Schedule Generation**: AI-powered personalized study schedules
- **Task Management**: Comprehensive tracking of assignments and deadlines
- **Revision Support**: Smart revision notes and study material organization
- **Quiz & Assessment**: Interactive quizzes with immediate feedback
- **Progress Tracking**: Personal productivity metrics and learning analytics
- **Classroom Participation**: Join and collaborate within classroom communities

### For Faculty
- **Dashboard Analytics**: Monitor student progress and classroom performance
- **Classroom Management**: Create and manage student cohorts
- **Resource Management**: Distribute and organize learning materials
- **Student Roster**: Comprehensive class enrollment and attendance
- **Assessment Tools**: Create and manage quizzes and evaluations
- **Notification System**: Real-time communication with students

## Technical Architecture

**Platform**: Web-based, cloud-ready application  
**Backend**: Flask (Python) microframework with RESTful APIs  
**Database**: SQLite with extensibility for enterprise databases  
**Frontend**: Responsive HTML5/CSS3/JavaScript with Bootstrap 5  
**AI Integration**: OpenAI API for schedule generation and learning optimization

## System Components

- **Authentication Module**: Secure user authentication and role-based access control
- **Classroom Management**: Multi-tenant classroom creation and management
- **AI Engine**: Intelligent schedule generation and learning recommendations
- **Task Management System**: Assignment tracking and deadline management
- **Quiz Module**: Interactive assessment and evaluation framework
- **Notification Service**: Real-time alerts and communication
- **Analytics Engine**: Student progress tracking and performance metrics
- **Resource Storage**: Cloud-ready file management system

## Use Cases

1. **K-12 Education**: Support teachers in managing multiple classrooms with automated progress tracking
2. **Higher Education**: Enhance student engagement through AI-personalized study plans
3. **Tutoring Centers**: Streamline tutor-student interaction and session management
4. **Corporate Training**: Facilitate employee onboarding and skill development
5. **Online Learning Platforms**: Integrate as a learning management backbone

## Key Technologies

- **Web Framework**: Flask 2.x
- **Database**: SQLite 3.x
- **Frontend Framework**: Bootstrap 5
- **AI/ML APIs**: OpenAI (GPT)
- **Deployment**: Gunicorn WSGI server

## Requirements

- Python 3.8+
- Internet connectivity (for AI features)

## Installation & Setup

```bash
python -m venv .venv
.venv\Scripts\activate  # or source .venv/bin/activate

pip install -r requirements.txt
python app.py
```

### Configuration

```env
SECRET_KEY=your_secret_key
OPENAI_API_KEY=your_openai_api_key
```

## Deployment

For production environments:
```bash
gunicorn --bind 0.0.0.0:5000 app:app
```

## Project Structure

```text
AI-Smart-Collaborative-Classroom-/
├── app.py                          # Application entry point & WSGI target (app:app)
├── classroom_app/                  # Modular Flask backend package
│   ├── __init__.py                 # Application factory (create_app), template filters, context processors
│   ├── config.py                   # Environment & runtime paths (database, uploads, hosted detection)
│   ├── database.py                 # SQLite connection helper, schema setup & migrations (init_db)
│   ├── auth_utils.py               # Authentication decorators (login_required)
│   ├── router.py                   # Lightweight domain router preserving Flask endpoint names
│   ├── routes/                     # Feature-grouped HTTP route controllers
│   │   ├── auth.py                 # Login, signup, logout, password reset, profile, settings
│   │   ├── classrooms.py           # Classrooms, enrollment, chat, resources, assignments, submissions, preview
│   │   ├── dashboard.py            # Landing page, student/faculty dashboards, unified resources view
│   │   ├── notifications.py        # Study reminders & real-time notification APIs
│   │   ├── planner.py              # Subjects, AI study planner, tasks, study sessions, data & CSV/ZIP exports
│   │   ├── quizzes.py              # Practice & live quizzes, CodeQuest & quiz exports
│   │   ├── revision_notes.py       # Private & classroom revision notes CRUD/preview/download
│   │   ├── students.py             # Student roster & direct student-faculty chat APIs
│   │   ├── tests.py                # Proctored online exams (faculty builder/evaluate/monitor + student exam APIs)
│   │   └── vclass.py               # V-Class live virtual classroom, proctoring warnings & Excel reports
│   └── services/                   # Domain business logic separated from HTTP handlers
│       ├── classroom_service.py    # Class code generation & revision note access control
│       ├── dashboard_service.py    # Student dashboard context aggregation
│       ├── document_service.py     # PDF/DOCX/PPTX/XLSX/text preview & slide export
│       ├── export_service.py       # Analytics dataframe builder
│       ├── quiz_service.py         # Quiz source extraction, NLP fallback, sanitization & TXT export
│       ├── schedule_service.py     # Missed-session auto-rescheduling & schedule regeneration
│       ├── test_service.py         # Test question parsing, assignments, roster & student test queries
│       └── vclass_service.py       # V-Class session lifecycle, attendance, warnings & openpyxl export
├── ai_engine/                      # AI scheduling & MCQ generation engines
├── utils/                          # Productivity tracker & test/proctoring helpers
├── templates/                      # Jinja2 HTML templates
├── static/                         # CSS, JavaScript, and uploaded media assets
└── tests/                          # Automated test suite
```
