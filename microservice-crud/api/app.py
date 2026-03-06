from flask import Flask, request, jsonify, url_for
from flask_cors import CORS
import psycopg2
from psycopg2.extras import RealDictCursor
from minio import Minio
from minio.error import S3Error
import os
import uuid
from datetime import datetime
import logging
from config import Config
import time

app = Flask(__name__)
CORS(app)
logging.basicConfig(level=logging.INFO)

# Configuration
config = Config()

# Database connection
def get_db_connection():
    retries = 5
    while retries > 0:
        try:
            conn = psycopg2.connect(
                host=config.DB_HOST,
                port=config.DB_PORT,
                database=config.DB_NAME,
                user=config.DB_USER,
                password=config.DB_PASSWORD,
                cursor_factory=RealDictCursor
            )
            return conn
        except Exception as e:
            logging.error(f"Database connection failed: {e}")
            retries -= 1
            time.sleep(5)
    raise Exception("Could not connect to database after multiple retries")

# MinIO client
def get_minio_client():
    return Minio(
        config.MINIO_ENDPOINT,
        access_key=config.MINIO_ACCESS_KEY,
        secret_key=config.MINIO_SECRET_KEY,
        secure=config.MINIO_SECURE
    )

# Initialize database
def init_db():
    conn = get_db_connection()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id VARCHAR(36) PRIMARY KEY,
            name VARCHAR(100) NOT NULL,
            email VARCHAR(100) UNIQUE NOT NULL,
            photo_url TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    cur.close()
    conn.close()
    logging.info("Database initialized")

# Initialize MinIO bucket
def init_minio():
    client = get_minio_client()
    try:
        if not client.bucket_exists(config.MINIO_BUCKET):
            client.make_bucket(config.MINIO_BUCKET)
            logging.info(f"Bucket {config.MINIO_BUCKET} created")
    except S3Error as e:
        logging.error(f"MinIO initialization error: {e}")

# File validation
def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in config.ALLOWED_EXTENSIONS

# Routes
@app.route('/health', methods=['GET'])
def health():
    return jsonify({"status": "healthy"}), 200

@app.route('/users', methods=['POST'])
def create_user():
    try:
        # Check if file is uploaded
        if 'photo' not in request.files:
            return jsonify({"error": "No photo uploaded"}), 400
        
        file = request.files['photo']
        name = request.form.get('name')
        email = request.form.get('email')
        
        # Validate input
        if not name or not email:
            return jsonify({"error": "Name and email are required"}), 400
        
        if len(name) > 100:
            return jsonify({"error": "Name too long"}), 400
        
        if '@' not in email:
            return jsonify({"error": "Invalid email format"}), 400
        
        if file.filename == '':
            return jsonify({"error": "No file selected"}), 400
        
        if not allowed_file(file.filename):
            return jsonify({"error": "File type not allowed"}), 400
        
        # Check file size
        file.seek(0, os.SEEK_END)
        file_size = file.tell()
        file.seek(0)
        
        if file_size > config.MAX_FILE_SIZE:
            return jsonify({"error": "File too large (max 5MB)"}), 400
        
        # Generate unique ID
        user_id = str(uuid.uuid4())
        
        # Upload to MinIO
        client = get_minio_client()
        file_ext = file.filename.rsplit('.', 1)[1].lower()
        object_name = f"{user_id}/{uuid.uuid4()}.{file_ext}"
        
        # Upload file
        file.seek(0)
        client.put_object(
            config.MINIO_BUCKET,
            object_name,
            file,
            file_size,
            content_type=file.content_type
        )
        
        # Generate photo URL
        photo_url = f"http://{config.MINIO_ENDPOINT}/{config.MINIO_BUCKET}/{object_name}"
        
        # Save to database
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO users (id, name, email, photo_url) VALUES (%s, %s, %s, %s)",
            (user_id, name, email, photo_url)
        )
        conn.commit()
        cur.close()
        conn.close()
        
        return jsonify({
            "id": user_id,
            "name": name,
            "email": email,
            "photo_url": photo_url
        }), 201
        
    except Exception as e:
        logging.error(f"Error creating user: {e}")
        return jsonify({"error": str(e)}), 500

@app.route('/users', methods=['GET'])
def get_users():
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT id, name, email, photo_url, created_at FROM users ORDER BY created_at DESC")
        users = cur.fetchall()
        cur.close()
        conn.close()
        
        return jsonify(users), 200
    except Exception as e:
        logging.error(f"Error fetching users: {e}")
        return jsonify({"error": str(e)}), 500

@app.route('/users/<user_id>', methods=['GET'])
def get_user(user_id):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        cur.execute("SELECT id, name, email, photo_url, created_at FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        cur.close()
        conn.close()
        
        if user:
            return jsonify(user), 200
        else:
            return jsonify({"error": "User not found"}), 404
    except Exception as e:
        logging.error(f"Error fetching user: {e}")
        return jsonify({"error": str(e)}), 500

@app.route('/users/<user_id>', methods=['PUT'])
def update_user(user_id):
    try:
        # Get form data
        name = request.form.get('name')
        email = request.form.get('email')
        
        # Validate input
        if name and len(name) > 100:
            return jsonify({"error": "Name too long"}), 400
        
        if email and '@' not in email:
            return jsonify({"error": "Invalid email format"}), 400
        
        # Connect to database
        conn = get_db_connection()
        cur = conn.cursor()
        
        # Check if user exists
        cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        
        if not user:
            cur.close()
            conn.close()
            return jsonify({"error": "User not found"}), 404
        
        # Update fields
        update_fields = []
        values = []
        
        if name:
            update_fields.append("name = %s")
            values.append(name)
        
        if email:
            update_fields.append("email = %s")
            values.append(email)
        
        # Check if new photo is uploaded
        if 'photo' in request.files:
            file = request.files['photo']
            
            if file.filename != '':
                if not allowed_file(file.filename):
                    return jsonify({"error": "File type not allowed"}), 400
                
                # Check file size
                file.seek(0, os.SEEK_END)
                file_size = file.tell()
                file.seek(0)
                
                if file_size > config.MAX_FILE_SIZE:
                    return jsonify({"error": "File too large (max 5MB)"}), 400
                
                # Delete old photo from MinIO
                old_photo_url = user['photo_url']
                if old_photo_url:
                    try:
                        client = get_minio_client()
                        # Extract object name from URL
                        object_name = old_photo_url.split(f"{config.MINIO_BUCKET}/")[-1]
                        client.remove_object(config.MINIO_BUCKET, object_name)
                    except Exception as e:
                        logging.error(f"Error deleting old photo: {e}")
                
                # Upload new photo
                client = get_minio_client()
                file_ext = file.filename.rsplit('.', 1)[1].lower()
                object_name = f"{user_id}/{uuid.uuid4()}.{file_ext}"
                
                file.seek(0)
                client.put_object(
                    config.MINIO_BUCKET,
                    object_name,
                    file,
                    file_size,
                    content_type=file.content_type
                )
                
                new_photo_url = f"http://{config.MINIO_ENDPOINT}/{config.MINIO_BUCKET}/{object_name}"
                update_fields.append("photo_url = %s")
                values.append(new_photo_url)
        
        if update_fields:
            values.append(user_id)
            query = f"UPDATE users SET {', '.join(update_fields)}, updated_at = CURRENT_TIMESTAMP WHERE id = %s"
            cur.execute(query, values)
            conn.commit()
        
        # Get updated user
        cur.execute("SELECT id, name, email, photo_url, created_at FROM users WHERE id = %s", (user_id,))
        updated_user = cur.fetchone()
        cur.close()
        conn.close()
        
        return jsonify(updated_user), 200
        
    except Exception as e:
        logging.error(f"Error updating user: {e}")
        return jsonify({"error": str(e)}), 500

@app.route('/users/<user_id>', methods=['DELETE'])
def delete_user(user_id):
    try:
        conn = get_db_connection()
        cur = conn.cursor()
        
        # Get user data
        cur.execute("SELECT photo_url FROM users WHERE id = %s", (user_id,))
        user = cur.fetchone()
        
        if not user:
            cur.close()
            conn.close()
            return jsonify({"error": "User not found"}), 404
        
        # Delete photo from MinIO
        if user['photo_url']:
            try:
                client = get_minio_client()
                object_name = user['photo_url'].split(f"{config.MINIO_BUCKET}/")[-1]
                client.remove_object(config.MINIO_BUCKET, object_name)
            except Exception as e:
                logging.error(f"Error deleting photo from MinIO: {e}")
        
        # Delete from database
        cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
        conn.commit()
        cur.close()
        conn.close()
        
        return jsonify({"message": "User deleted successfully"}), 200
        
    except Exception as e:
        logging.error(f"Error deleting user: {e}")
        return jsonify({"error": str(e)}), 500

if __name__ == '__main__':
    # Wait for services to be ready
    time.sleep(10)
    init_db()
    init_minio()
    app.run(host='0.0.0.0', port=8080, debug=True)
