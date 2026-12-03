from app.agent.Assistant.config import get_model

try:
    print("Testing Groq connection...")

    response = get_model("fast").invoke(
        "Reply with exactly these two words: Groq works"
    )

    print("\nGroq response:")
    print(response.content)

except Exception as error:
    print("\nGroq test failed:")
    print(f"Error type: {type(error).__name__}")
    print(f"Error: {error}")